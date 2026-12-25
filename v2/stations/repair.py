"""Baseline repair: when a repo's tests do not run, ask the scout model for better install/test commands.

The reply is executed, so it is only ever used after `refuse_command` accepted it (an allowlist).
"""
from __future__ import annotations

from v2.commands import VENV_PYTHON, find_uv, normalise_proposal, refuse_command
from v2.runctx2 import RunV2, json_object

SYSTEM = """You repair the install and test commands of an existing repository whose test suite does not start.
You get the commands that were tried, the end of their output, and facts about the repo. Find the cause and
reply with replacement commands.

Reply with a JSON object ONLY (no prose, no code fence):
{{"install": "<command, or empty to keep the current one>", "test": "<command, or empty to keep the current one>",
 "reason": "<the cause, one sentence>"}}

Rules (anything else is refused):
- Commands run from the repo root. Several steps are joined with && only: no pipes, quotes, variables, cd or paths
  outside the repo. Use --prefix=<dir> (npm) or --filter=<package> (pnpm) for a sub-package.
- Allowed tools: npm/pnpm/yarn (install, ci, test, run <test, build, generate or db script>); {python} (-m pytest,
  -m unittest or a script of the repo); {pip}; go; cargo; mvn; gradle; docker compose up -d --wait.
- Never install globally. Only packages from the repo's own manifests, plus the usual test tools, can be installed.
- "test" must run the project's whole test suite once (no watch mode) and print its pass/fail counts.
- You cannot change files. If no command can help, reply {{}}."""


def _system() -> str:
    pip = ("uv venv .venv --python 3.12, uv pip install -p .venv -r <file>, uv sync" if find_uv()
           else "python -m pip install -r <file>")
    return SYSTEM.format(python=VENV_PYTHON.replace("\\", "/") if find_uv() else "python", pip=pip)


def propose_commands(run: RunV2, commands: dict, failure: str, facts: str) -> tuple[dict[str, str], str]:
    """Ask for replacement commands; returns (checked commands that differ from the current ones, the refusal
    to tell the model about). Both empty means there is nothing (more) to try. Never raises."""
    prompt = (f"## Commands tried\ninstall: {commands.get('install') or '(none)'}\n"
              f"test: {commands.get('test') or '(none)'}\n\n## What went wrong\n{failure}\n\n{facts}\n")
    try:
        reply = json_object(run.call("scout", "repair", _system(), prompt))
    except Exception as error:  # the model is down: the baseline simply stays unrepaired
        run.log.emit("decision", text=f"baseline repair: no answer from the model ({type(error).__name__})")
        return {}, ""
    proposal, refusals = {}, []
    for key in ("install", "test"):
        command = normalise_proposal(str(reply.get(key) or ""))
        if not command or command == commands.get(key):
            continue
        reason = refuse_command(command, run.repo)
        if reason:
            refusals.append(f"{key} command `{command[:200]}` was refused: {reason}")
            run.log.emit("decision", text=f"baseline repair: {refusals[-1]}")
        else:
            proposal[key] = command
    if not proposal and not refusals:
        run.log.emit("decision", text="baseline repair: the model has no other commands to try"
                                      + (f" ({str(reply['reason'])[:200]})" if reply.get("reason") else ""))
    return proposal, "\n".join(refusals)
