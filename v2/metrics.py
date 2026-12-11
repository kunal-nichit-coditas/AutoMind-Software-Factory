"""Progress numbers for the central report, derived from the run's event list (a pure function).

Notes on what the events can tell us:
- `commits` counts merged `pr` events (one per task plus the final merge). The factory's own chore
  commits are not events, so they are not counted.
- `tests` comes from the latest `gate_result` (per task) or `tests_result` (Accept) event that has counts; `available` is False
  until one exists.
- `total` tasks comes from the optional `tasks` list (tasks.json, which includes pending ones);
  without it, only tasks seen in events are counted.
"""
from v2.settings import ROLES, Settings
from v2.tasks import Task

STATUSES = ("done", "failed", "skipped", "cancelled")


def metrics(events: list[dict], settings: Settings, now: float, tasks: list[Task] | None = None) -> dict:
    """Everything the report says about the run so far."""
    status, stage, run_id = "RUNNING", "starting", ""
    task_status: dict[str, str] = {}
    current_task = None
    prs_merged = 0
    tests = {"available": False, "passed": 0, "failed": 0}
    tokens = {"prompt": 0, "completion": 0, "total": 0, "by_role": {}}
    cost = 0.0
    human_inputs: list[dict] = []
    change_requests: dict[str, dict] = {}
    providers = _primaries(settings)  # role -> the provider currently answering it
    provider_switches: list[dict] = []

    for event in events:
        kind = event.get("type")
        if kind == "run_started":
            run_id = event.get("run_id", run_id)
        elif kind == "run_finished":
            status = event.get("status", status)
        elif kind == "stage":
            stage = event.get("name", stage)
        elif kind == "task_started":
            current_task = event.get("id")
            task_status[current_task] = "running"
        elif kind == "task_finished":
            task_status[event.get("id")] = event.get("status", "done")
            if current_task == event.get("id"):
                current_task = None
        elif kind == "pr" and event.get("merged"):
            prs_merged += 1
        elif kind == "gate_result" and event.get("available"):
            tests = {"available": True, "passed": event.get("passed", 0), "failed": event.get("failed", 0)}
        elif kind == "tests_result":
            tests = {"available": True, "passed": event.get("passed", 0), "failed": event.get("failed", 0)}
        elif kind == "human_input":
            human_inputs.append({"question": event.get("question"), "answer": event.get("answer")})
        elif kind == "change_request_received":
            change_requests.setdefault(event.get("id"), {"id": event.get("id"), "applied": False})
        elif kind == "change_request_applied":
            change_requests.setdefault(event.get("id"), {"id": event.get("id"), "applied": False})["applied"] = True
        elif kind == "llm_usage":
            cost += _add_usage(tokens, event, settings)
            if event.get("provider") and event.get("status") == 200:
                providers[event.get("role", "?")] = event["provider"]
        elif kind == "provider_switched":
            providers[event.get("role", "?")] = event.get("to")
            provider_switches.append({k: event.get(k) for k in ("role", "from", "to", "reason", "t")})

    for task in tasks or []:  # tasks.json knows pending tasks; events know the latest status of the others
        task_status.setdefault(task.id, task.status)
    counts = list(task_status.values())
    last = events[-1] if events else None
    return {
        "team": settings.report.team,
        "run_id": run_id,
        "status": status,
        "stage": stage,
        "current_task": current_task,
        "tasks": {"total": len(task_status), **{s: counts.count(s) for s in STATUSES}},
        "commits": prs_merged,
        "prs_merged": prs_merged,
        "tests": tests,
        "tokens": tokens,
        "cost_usd": round(cost, 6),
        "elapsed_s": round(now - events[0]["t"], 1) if events else 0.0,
        "human_inputs": human_inputs,
        "change_requests": list(change_requests.values()),
        "providers": providers,
        "provider_switches": provider_switches,
        "last_event": {"type": last.get("type"), "i": last.get("i")} if last else None,
        "updated_at": now,
    }


def _add_usage(tokens: dict, event: dict, settings: Settings) -> float:
    """Add one llm_usage event to the token totals; returns its cost in USD (unknown tokens count as 0)."""
    prompt, completion = event.get("prompt_tokens"), event.get("completion_tokens")
    if event.get("usage_estimated"):
        completion = event.get("completion_tokens_est", completion)
    if prompt is None or completion is None:
        return 0.0
    role = event.get("role", "?")
    by_role = tokens["by_role"].setdefault(role, {"prompt": 0, "completion": 0})
    by_role["prompt"] += prompt
    by_role["completion"] += completion
    tokens["prompt"] += prompt
    tokens["completion"] += completion
    tokens["total"] += prompt + completion
    model = settings.prices_for(role, event.get("provider"))  # prices follow the provider that answered
    if model is None:
        return 0.0
    return (prompt * model.price_in_per_m + completion * model.price_out_per_m) / 1_000_000


def _primaries(settings: Settings) -> dict[str, str]:
    """Each run role's primary provider name (roles without a model are left out)."""
    names = {}
    for role in ROLES:
        try:
            names[role] = settings.role(role).name or role
        except KeyError:
            pass
    return names
