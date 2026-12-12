"""Deliver station: write `factory-logs/REPORT.md`, commit the factory's record, open the final PR.

The report is built from the event log (the single source of truth): tokens per role, change
requests, human inputs and PR links all come from events, so it matches what the dashboard showed.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from v2.repo import GitError, GitHub, commit_count, commit_paths, git, integrate
from v2.runctx2 import RunV2
from v2.standards import report_section
from v2.stations.accept import AcceptResult, ac_lines
from v2.tasks import Task

EVENT_LOG = "factory-logs/events.jsonl"  # the live log: never tracked
REPORTS_LOG = "factory-logs/reports.jsonl"  # appended by the reporter thread at any time: never tracked either
LIVE_FILES = [EVENT_LOG, REPORTS_LOG]
PR_BODY_CHARS = 60_000  # GitHub refuses bodies over 65 536 characters
FACTORY_INTRO = """# FACTORY.md

This repository was changed by **AutoMind**, an autonomous software factory, without a person writing code.

**How it works.** Scout reads the codebase and runs the existing tests (the baseline) → Spec turns the problem
into numbered acceptance criteria and records its assumptions → Plan splits the work into small tasks → for each
task: Aider writes the code, deterministic gates check it (lint, typecheck/build, tests vs the baseline, frozen
existing tests, protected files), a second model reviews the diff, and the task is merged into the default branch
and pushed → new GitHub issues are picked up as change requests and replanned → Accept checks every criterion
against the whole change → this report.

**How it tested its own work.** Every task passes the project's own test suite (no new failures against the
baseline, existing tests may not be edited or deleted), plus a separate reviewer model before it is merged; Accept
re-runs everything at the end. **Decisions** (assumptions, retries, provider switches, skipped work) are listed
below and in full in `factory-logs/` (events, prompts and replies of every model call, reviews, Aider logs).

---

"""
DELIVERS_CODE = ("DONE", "PARTIAL")  # only these statuses bring the work into the default branch


def _cell(text) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _tokens_by_role(run: RunV2) -> dict[str, list]:
    """role -> [answered calls, prompt tokens, completion tokens, cost], from the llm_usage events.

    Only status-200 events count as calls; retries and failovers are upstream attempts, not calls."""
    totals: dict[str, list] = {}
    for event in run.log.since(0):
        if event["type"] == "llm_usage":
            role = str(event.get("role") or "?")
            row = totals.setdefault(role, [0, 0, 0, 0.0])
            tokens_in, tokens_out = event.get("prompt_tokens") or 0, event.get("completion_tokens") or 0
            if event.get("usage_estimated"):  # same rule as v2.metrics: the endpoint under-reported
                tokens_out = event.get("completion_tokens_est") or tokens_out
            row[0] += 1 if event.get("status") == 200 else 0
            row[1] += tokens_in
            row[2] += tokens_out
            row[3] += _cost(run, role, event.get("provider"), tokens_in, tokens_out)
    return totals


def _cost(run: RunV2, role: str, provider: str | None, tokens_in: int, tokens_out: int) -> float:
    """Estimated cost from the price table in factory.toml: the answering provider's prices, else the role's."""
    model = run.settings.prices_for(role, provider)
    if model is None:
        return 0.0
    return (tokens_in * model.price_in_per_m + tokens_out * model.price_out_per_m) / 1_000_000


def build_report(run: RunV2, status: str, problem: str, spec: str, tasks: list[Task],
                 acceptance: AcceptResult | None, commits: int | None) -> str:
    """The whole REPORT.md text."""
    events = run.log.since(0)
    minutes = run.elapsed_s() / 60
    done = [t for t in tasks if t.status == "done"]
    pr_by_task = {e.get("id"): e for e in events if e["type"] == "pr"}

    lines = [f"# AutoMind run report: {status}", "",
             f"- Run: `{run.run_id}` on branch `{run.integration_branch}`",
             f"- Finished: {time.strftime('%Y-%m-%d %H:%M')}; elapsed {minutes:.1f} min",
             f"- Tasks done: {len(done)}/{len(tasks)}",
             f"- Commits on the integration branch: {commits if commits is not None else 'unknown'}",
             "", "## Problem", "", problem.strip()[:2000] or "(none)", ""]

    lines += ["## Acceptance criteria", ""]
    if acceptance is None:
        lines += ["Not checked (no finished work to accept).", ""]
    else:
        texts = ac_lines(spec)
        lines += ["| AC | Met | Criterion |", "| --- | --- | --- |"]
        lines += [f"| {ac} | {'yes' if met else 'NO'} | {_cell(texts.get(ac, ''))} |"
                  for ac, met in acceptance.acs.items()]
        if not acceptance.acs:
            lines += ["| - | NO | acceptance criteria could not be verified (no criteria were evaluated) |"]
        lines += ["", f"Reviewer notes: {acceptance.notes or '(none)'}", ""]
        lines += ["## Tests", "", f"- Tests: {acceptance.test_summary} (ok: {acceptance.tests_ok})",
                  f"- Lint not worse than baseline: {acceptance.lint_ok}", ""]

    lines += ["## Tasks", "", "| ID | Title | Status | PR / merge |", "| --- | --- | --- | --- |"]
    for task in tasks:
        pr = pr_by_task.get(task.id)
        link = (pr.get("url") or pr.get("mode", "")) if pr else ""
        lines.append(f"| {task.id} | {_cell(task.title)} | {task.status} | {_cell(link)} |")
    lines.append("")

    lines += report_section(run)

    received = [e for e in events if e["type"] == "change_request_received"]
    applied = {e.get("id"): e.get("summary", "") for e in events if e["type"] == "change_request_applied"}
    lines += ["## Change requests", ""]
    lines += [f"- {e.get('id')}: {_cell(e.get('text', ''))[:300]} → "
              f"{'applied: ' + _cell(applied[e.get('id')]) if e.get('id') in applied else 'not applied'}"
              for e in received] or ["- none"]
    lines.append("")

    lines += ["## Human inputs", ""]
    lines += [f"- Q: {_cell(e.get('question', ''))} → A: {_cell(e.get('answer', ''))}"
              for e in events if e["type"] == "human_input"] or ["- none (fully autonomous)"]
    lines.append("")

    lines += ["## Tokens and cost", "", "| Role | Calls | Tokens in | Tokens out | Est. cost (USD) |",
              "| --- | --- | --- | --- | --- |"]
    total_cost = 0.0
    for role, (calls, tokens_in, tokens_out, cost) in sorted(_tokens_by_role(run).items()):
        total_cost += cost
        lines.append(f"| {role} | {calls} | {tokens_in} | {tokens_out} | {cost:.4f} |")
    lines += ["", f"Total estimated cost: {total_cost:.4f} USD", ""]

    switches = [e for e in events if e["type"] == "provider_switched"]
    lines += ["## Model providers", ""]
    lines += [f"- {e.get('role')}: {e.get('from')} → {e.get('to')} ({_cell(e.get('reason', ''))})"
              for e in switches] or ["- no provider switches (every call used the primary)"]
    lines.append("")

    links = [e.get("url") for e in events if e["type"] == "pr" and e.get("url")]
    lines += ["## Pull requests", ""] + ([f"- {url}" for url in links] or ["- none (local merges)"])
    lines += ["", "The final pull request (integration → default branch) is opened right after this report.", ""]
    return "\n".join(lines)


def deliver(run: RunV2, status: str, problem: str, spec: str, tasks: list[Task],
            acceptance: AcceptResult | None, default: str, github: GitHub | None) -> str:
    """Write the report, commit `factory-logs/` with a snapshot of the event log, open the final PR.

    Always ends on the default branch, so the next run starts from it. Returns the status.
    """
    run.log.emit("stage", name="deliver")
    if status in DELIVERS_CODE:
        from v2.browser import browser_check
        check = browser_check(run)  # open the app in a real browser, screenshot it (best effort, bounded)
        if check.get("screenshot"):
            run.log.emit("decision", text=f"browser screenshot: {check['screenshot']}")
    base = getattr(run, "base_sha", None)
    commits = (int(git(["rev-list", "--count", f"{base}..HEAD"], run.repo, check=False) or 0)
               if base else commit_count(run.repo, default))
    report = build_report(run, status, problem, spec, tasks, acceptance, commits)
    run.save("REPORT.md", report)
    (run.repo / "FACTORY.md").write_text(FACTORY_INTRO + report, encoding="utf-8", newline="\n")
    run.log.emit("run_finished", status=status)

    # The live logs are never tracked (they keep growing); the run's record is a copy of them.
    for name in ("events.jsonl", "reports.jsonl"):
        live = run.factory_dir / name
        if live.is_file():
            run.save(f"runs/{run.run_id}/{name}", live.read_text(encoding="utf-8", errors="replace"))
    commit_paths(run.repo, ["factory-logs", "FACTORY.md"], "chore(factory): run report")
    outcome = _final_pr(run, status, default, github)
    git(["checkout", default], run.repo, check=False)

    if outcome:
        run.log.emit("pr", id="final", mode=outcome.get("mode"), url=outcome.get("pr_url"),
                     merged=outcome.get("merged"), sha=outcome.get("sha"), pr_open=outcome.get("pr_open"))
        if outcome.get("error"):
            run.log.emit("decision", text=f"final PR: {outcome['error']}")
    else:
        run.log.emit("decision", text=f"status {status} → no final PR; the work stays on {run.integration_branch}")
    return status


STALE_AT_START = ("tasks.json", "tasks.md", "REPORT.md")  # a previous run's plan and report (still in git history)


def clear_previous_plan(factory_dir: Path) -> None:
    """Before a new run: remove the previous run's task list and report, so the dashboard and the progress
    reported to the organisers never show the old run's tasks (e.g. "T01 failed") while the new one starts."""
    for name in STALE_AT_START:
        try:
            (Path(factory_dir) / name).unlink(missing_ok=True)
        except OSError:
            pass


def archive_live_log(factory_dir: Path) -> None:
    """Before a new run opens the live log: move a previous run's log to `runs/<its run id>/`.

    If Deliver already committed a snapshot there, the live copy is simply removed.
    """
    live = Path(factory_dir) / "events.jsonl"
    if not live.is_file():
        return
    run_id = time.strftime("%Y%m%d-%H%M%S", time.localtime(live.stat().st_mtime))
    for line in live.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "run_started" and event.get("run_id"):
            run_id = re.sub(r"[^\w.-]", "_", str(event["run_id"]))
            break
    target = Path(factory_dir) / "runs" / run_id / "events.jsonl"
    if target.exists():
        live.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(live, target)


def _final_pr(run: RunV2, status: str, default: str, github: GitHub | None) -> dict | None:
    """Integration branch → default branch: merged when `merge_final`, else a PR left open. Never raises."""
    if status not in DELIVERS_CODE:
        return None
    if run.integration_branch == default:  # tasks were merged into the default branch as they finished
        try:
            if git(["remote", "get-url", "origin"], run.repo, check=False):
                git(["push", "origin", default], run.repo)
            return {"mode": "direct", "pr_url": None, "merged": True,
                    "sha": git(["rev-parse", "HEAD"], run.repo), "pr_open": False}
        except GitError as exc:
            return {"mode": "direct", "pr_url": None, "merged": True, "sha": None, "pr_open": False,
                    "error": f"push failed: {str(exc)[-200:]}"}
    title = f"AutoMind run {run.run_id}: {status}"
    body = (run.factory_dir / "REPORT.md").read_text(encoding="utf-8")[:PR_BODY_CHARS]
    try:
        if run.settings.git.merge_final:
            return integrate(run.repo, run.integration_branch, default, title, body, github)
        if github is not None and github.available(run.repo):
            github.push(run.repo, default)
            github.push(run.repo, run.integration_branch)
            url = github.open_pr(run.repo, run.integration_branch, default, title, body)
            return {"mode": "pr", "pr_url": url, "merged": False, "sha": None, "pr_open": True}
        return {"mode": "local", "pr_url": None, "merged": False, "sha": None, "pr_open": False,
                "error": f"merge_final is off and GitHub is unavailable → merge {run.integration_branch} yourself"}
    except GitError as exc:
        git(["merge", "--abort"], run.repo, check=False)
        return {"mode": "failed", "pr_url": None, "merged": False, "sha": None, "pr_open": False,
                "error": f"could not deliver ({str(exc)[-300:]}) → the work stays on {run.integration_branch}"}
