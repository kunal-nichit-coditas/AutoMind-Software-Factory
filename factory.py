"""The software factory: one request goes in, a tested, reviewed, zipped app comes out.

Read `run_factory` top to bottom; it is the whole cycle:
spec -> blocker handling -> optional approval -> plan -> test gate -> review gate -> package.
"""
import argparse
import errno
import shutil
import sys
import time
from pathlib import Path
from typing import Callable

import config
import events
from llm import Ask, MissingKeyError, make_gemini_ask
from runctx import Run
from stations import s1_spec, s2_plan, s3_code, s4_test, s5_review, s6_package
from stations.s4_test import TestResult

HumanAsk = Callable[[str], str]                    # blocker question -> the person's answer
Checkpoint = Callable[[str], tuple[str, str]]      # spec text -> (approve | edit | stop, feedback)

NO_HUMAN_FEEDBACK = ("No human is available to answer. Make your best reasonable assumption, "
                     "record it under Assumptions, and do not reply with BLOCKER.")
MAX_QUESTIONS = 2
FAKE_DELAY_SECONDS = 1.5  # per model call with --fake, so the dashboard is watchable


# ---------------------------------------------------------------- terminal helpers

def terminal_question(question: str) -> str:
    print("The factory is blocked and needs one answer:")
    print(question)
    return input("> ")


def terminal_checkpoint(spec: str) -> tuple[str, str]:
    print("\n" + spec + "\n")
    choice = input("Approve spec? [y]es / [n]o (stop) / [e]dit: ").strip().lower()
    if choice.startswith("e"):
        return "edit", input("What should change? ")
    if choice.startswith("y"):
        return "approve", ""
    return "stop", ""


# ---------------------------------------------------------------- the test gate

def build_until_green(run: Run, spec: str, plan: str, feedback: str | None) -> TestResult | None:
    """Code -> test, up to MAX_TEST_ATTEMPTS times. Returns the passing result, or None."""
    max_attempts = config.MAX_TEST_ATTEMPTS
    for n in range(1, max_attempts + 1):
        run.code_attempts += 1  # run-wide number, so attempt files never overwrite each other
        written = s3_code.write_code(run, spec, plan, run.code_attempts, feedback)
        result = s4_test.run_tests(run, run.code_attempts) if written else None

        if result and result.ok:
            _save_last_passing(run)
            run.log.emit("decision", text="tests passed → saved as last passing version")
            return result

        if n == max_attempts:
            run.log.emit("decision", text=f"tests still failing after {max_attempts} attempts")
            return None
        if result:
            summary = events.tests_summary(result.ok, result.passed, result.failed, result.timed_out)
            run.log.emit("decision", text=f"{summary} → back to coder, attempt {n + 1} of {max_attempts}")
            feedback = "Tests failed:\n" + result.output
        else:
            run.log.emit("decision", text=f"coder wrote no files → back to coder, attempt {n + 1} of {max_attempts}")
            feedback = "Your last reply contained no files. Reply with === FILE: path === blocks."
    return None


def _save_last_passing(run: Run) -> None:
    _replace_dir(run.app_dir, run.run_dir / "app-last-passing")


def _restore_last_passing(run: Run) -> None:
    _replace_dir(run.run_dir / "app-last-passing", run.app_dir)


def _replace_dir(source: Path, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)


# ---------------------------------------------------------------- the cycle

def run_factory(request: str, ask: Ask, human: HumanAsk | None = None, approve_spec: Checkpoint | None = None,
                runs_dir: Path = config.RUNS_DIR, echo: bool = True,
                on_run_created: Callable[[Run], None] | None = None) -> str:
    run = Run.create(request, ask, runs_dir, echo=echo)
    if on_run_created:
        on_run_created(run)
    try:
        status = _run_cycle(run, request, human, approve_spec)
    except Exception as error:
        run.log.emit("decision", text=f"run crashed: {type(error).__name__}: {error}")
        run.log.emit("run_finished", status="CRASHED")
        _write_factory_log(run, "CRASHED")
        raise
    run.log.emit("run_finished", status=status)
    _write_factory_log(run, status)
    return status


def _run_cycle(run: Run, request: str, human: HumanAsk | None, approve_spec: Checkpoint | None) -> str:
    # 1. Spec
    spec_attempt = 1  # one counter for the whole spec phase, so attempt numbers never repeat
    spec = s1_spec.make_spec(run, request)

    # 2. Blocker handling: ask the human (at most twice), otherwise make assumptions
    questions_asked = 0
    while (question := s1_spec.blocker_question(spec)) is not None:
        if human is None or questions_asked >= MAX_QUESTIONS:
            run.log.emit("decision", text="no human answer available → factory will assume")
            spec_attempt += 1
            spec = s1_spec.make_spec(run, request, feedback=NO_HUMAN_FEEDBACK, attempt=spec_attempt)
            if s1_spec.blocker_question(spec) is not None:
                run.log.emit("decision", text="spec station could not proceed even with assumptions")
                return "BLOCKED"
            break
        run.log.emit("checkpoint_waiting", kind="question", question=question, file="02-spec.md")
        answer = human(question)
        run.log.emit("checkpoint_answered", kind="question", decision="answered", feedback=answer)
        questions_asked += 1
        spec_attempt += 1
        spec = s1_spec.make_spec(run, request, feedback="Answer from the human: " + answer, attempt=spec_attempt)

    # 3. Optional approval (only when asked for with --approve-spec)
    if approve_spec is not None:
        while True:
            run.log.emit("checkpoint_waiting", kind="approve_spec", question="", file="02-spec.md")
            decision, feedback = approve_spec(spec)
            run.log.emit("checkpoint_answered", kind="approve_spec", decision=decision, feedback=feedback)
            if decision == "stop":
                run.log.emit("decision", text="human stopped the run at spec approval")
                return "STOPPED_BY_USER"
            if decision == "approve":
                break
            spec_attempt += 1
            spec = s1_spec.make_spec(run, request, feedback=feedback, attempt=spec_attempt)

    # 4. Plan
    plan = s2_plan.make_plan(run, spec)

    # 5. Test gate: code until the tests pass, or give up
    result = build_until_green(run, spec, plan, feedback=None)
    if result is None:
        return "FAILED_TESTS"

    # 6. Review gate: one rework round at most
    verdict, review_text = s5_review.review(run, spec, result.output, round_no=1)
    status = "DELIVERED" if verdict == "APPROVE" else "DELIVERED_WITH_REVIEW_NOTES"
    if verdict == "APPROVE":
        run.log.emit("decision", text="reviewer approved → packaging")
    elif config.MAX_REVIEW_REWORKS >= 1:
        run.log.emit("decision", text="reviewer requested changes → one rework round")
        notes = "The reviewer requested changes (all tests currently pass). Address these review notes without breaking the tests:\n" + review_text
        reworked = build_until_green(run, spec, plan, feedback=notes)
        if reworked is None:
            _restore_last_passing(run)
            run.log.emit("decision", text="rework broke the tests → restored last passing version")
        else:
            verdict, _ = s5_review.review(run, spec, reworked.output, round_no=2)
            if verdict == "APPROVE":
                status = "DELIVERED"
                run.log.emit("decision", text="reviewer approved the rework → packaging")
            else:
                run.log.emit("decision", text="reviewer still requests changes → delivering with review notes")

    # 7. Package
    s6_package.package(run, spec)
    return status


def _write_factory_log(run: Run, status: str) -> None:
    """factory-log.md: one timed line per event; finished stations also show how long they took."""
    lines = []
    started_at: dict[str, float] = {}  # station -> time of its latest station_started
    for e in run.log.since(0):
        line = time.strftime("%H:%M:%S", time.localtime(e["t"])) + " " + events.format_event(e)
        if e["type"] == "station_started":
            started_at[e["station"]] = e["t"]
        elif e["type"] == "station_finished" and e["station"] in started_at:
            line += f" (took {e['t'] - started_at[e['station']]:.1f}s)"
        lines.append(line)
    run.save("factory-log.md", "\n".join(lines) + f"\n\nFinal status: {status}\n")


# ---------------------------------------------------------------- command line

def positive_float(text: str) -> float:
    """argparse type for --speed: a number above zero."""
    value = float(text)
    if not value > 0:  # also refuses "nan"
        raise argparse.ArgumentTypeError(f"must be more than 0, got {text}")
    return value


def main(argv: list[str] | None = None) -> int:
    if getattr(sys.stdout, "reconfigure", None):
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Software factory: request in, tested app out.")
    parser.add_argument("request", nargs="?", help="what to build")
    parser.add_argument("--ui", action="store_true", help="run with the browser dashboard")
    parser.add_argument("--auto", action="store_true", help="never ask the human; assume instead")
    parser.add_argument("--replay", metavar="RUN_DIR", help="replay a finished run in the dashboard")
    parser.add_argument("--speed", type=positive_float, default=1.0, help="replay speed (more than 0)")
    parser.add_argument("--approve-spec", action="store_true", help="pause for approval of the spec")
    parser.add_argument("--fake", action="store_true", help="scripted model, no key needed")
    args = parser.parse_args(argv)

    if args.replay:
        return replay_run(args)
    if args.ui:
        return serve_dashboard(args)
    if not args.request:
        parser.error("a request is required, e.g. python factory.py \"a tip calculator\"")

    try:
        ask = _fake_ask() if args.fake else make_gemini_ask()
    except MissingKeyError as error:
        print(error)
        return 2

    status = run_factory(
        args.request, ask,
        human=None if args.auto else terminal_question,
        approve_spec=terminal_checkpoint if args.approve_spec else None,
        runs_dir=config.RUNS_DIR,
    )
    print(f"Final status: {status}")
    return 0 if status.startswith("DELIVERED") else 1


def replay_run(args: argparse.Namespace) -> int:
    """`--replay DIR`: play a saved run back in the terminal, or in the dashboard with `--ui`. No key needed."""
    from replay import replay

    run_dir = Path(args.replay)
    if args.ui:
        def start_run(request: str, dash) -> None:  # the request box is ignored in replay mode
            dash.attach_replay(events.EventLog(None, echo=True), run_dir)
            replay(run_dir, dash.log, args.speed)

        if not (run_dir / "events.jsonl").is_file():
            print(f"no events.jsonl in {run_dir} - is it a run folder?")
            return 1
        return serve_dashboard(args, start_run, autostart="replay")
    try:
        status = replay(run_dir, events.EventLog(None, echo=True), args.speed)
    except FileNotFoundError as error:
        print(error)
        return 1
    print(f"Final status: {status}")
    return 0 if status.startswith("DELIVERED") else 1


def serve_dashboard(args: argparse.Namespace, start_run=None, autostart: str | None = None) -> int:
    """`--ui`: serve the browser dashboard; runs start from the page (or from the command line).

    Replay passes its own `start_run` and an `autostart` text, so no key is needed.
    """
    import webbrowser
    from dashboard import Dashboard

    if start_run is None:
        try:
            ask = None if args.fake else make_gemini_ask()  # check the key before serving anything
        except MissingKeyError as error:
            print(error)
            return 2

        def start_run(request: str, dash: Dashboard) -> None:
            run_factory(
                request, _fake_ask() if args.fake else ask,  # a fresh scripted model for every fake run
                human=None if args.auto else dash.ask_human,
                approve_spec=dash.checkpoint if args.approve_spec else None,
                on_run_created=dash.attach,
            )

    dash = Dashboard(start_run, approve_spec=args.approve_spec)
    try:
        server = dash.serve(config.UI_HOST, config.UI_PORT)
    except OSError as error:
        if error.errno == errno.EADDRINUSE or getattr(error, "winerror", None) == 10048:
            print(f"port {config.UI_PORT} is busy — close the other factory window or change UI_PORT in config.py")
        else:
            print(f"could not start the dashboard on {config.UI_HOST}:{config.UI_PORT}: {error}")
        return 1

    url = f"http://{config.UI_HOST}:{config.UI_PORT}/"
    print(f"Dashboard: {url}   (press Ctrl+C to stop)")
    webbrowser.open(url)
    if autostart:
        dash.start(autostart)
    elif args.request:
        dash.start(args.request)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopping the dashboard.")
    finally:
        server.shutdown()
    return 0


def _fake_ask() -> Ask:
    """A scripted model for rehearsals; slowed down so a person can follow along."""
    # The demo-rehearsal fake lives with the test doubles; --fake reuses it so no key is needed.
    from tests.fakes import DEMO_REPLIES, FakeLLM
    fake = FakeLLM(DEMO_REPLIES)

    def ask(station: str, system: str, prompt: str) -> str:
        time.sleep(FAKE_DELAY_SECONDS)
        return fake(station, system, prompt)

    return ask


if __name__ == "__main__":
    sys.exit(main())
