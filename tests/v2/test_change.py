import json

from tests.fakes import FakeLLM
from tests.v2.fixtures import make_python_repo
from v2.inbox import ChangeInbox, submit_to_repo
from v2.runctx2 import RunV2
from v2.settings import Settings
from v2.stations.change import apply_change
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task, load_tasks

SPEC = "## Goal\nAdd mul.\nAC1: mul works\n"


def make_run(tmp_path, replies=None):
    repo = make_python_repo(tmp_path)
    run = RunV2.create(repo, Settings(), {"planner": FakeLLM(replies or {})}, echo=False, run_id="T")
    return run, repo


def events(repo):
    return [json.loads(l) for l in (repo / ".factory/events.jsonl").read_text(encoding="utf-8").splitlines()]


def task(id, status="pending", **kw):
    return Task(id, f"title {id}", "goal", ["calc.py"], [], ["AC1"], "t", status=status, **kw)


def test_change_request_replans_pending_only(tmp_path):
    reply = json.dumps({"spec": "NEW SPEC", "summary": "sum", "ops": {
        "keep": ["T03"],
        "update": [{"id": "T02", "title": "new title"}, {"id": "T01", "title": "hack"}],
        "cancel": ["T04", "T01"],
        "add": [{"id": "X", "title": "extra", "goal": "g", "files_to_edit": ["../evil.py", "new.py"],
                 "depends_on": ["T01"]}]}})
    run, repo = make_run(tmp_path, {"change": [reply]})
    tasks = [task("T01", "done"), task("T02", "failed"), task("T03"), task("T04")]
    tasks[1].status = "pending"
    spec, new = apply_change(run, "CR-1", "please change", SPEC, tasks, CodebaseInfo())
    by = {t.id: t for t in new}
    assert spec == "NEW SPEC" and [t.id for t in new] == ["T01", "T02", "T03", "T04", "T05"]
    assert by["T01"].title == "title T01" and by["T01"].status == "done"
    assert by["T02"].title == "new title" and by["T02"].status == "pending"
    assert by["T04"].status == "skipped"
    assert by["T05"].files_to_edit == ["new.py"] and by["T05"].depends_on == ["T01"]
    f = repo / ".factory"
    assert (f / "changes/CR-1-spec-before.md").read_text(encoding="utf-8") == SPEC
    assert (f / "02-spec.md").read_text(encoding="utf-8") == "NEW SPEC"
    assert "please change" in (f / "changes/CR-1.md").read_text(encoding="utf-8")
    assert [t.id for t in load_tasks(run)] == ["T01", "T02", "T03", "T04", "T05"]
    assert any(e["type"] == "change_request_applied" and e["id"] == "CR-1" for e in events(repo))


def test_fallback_task_on_garbage(tmp_path):
    run, repo = make_run(tmp_path, {"change": ["nope", "still nope"]})
    spec, new = apply_change(run, "CR-2", "do X", SPEC, [task("T01", "done")], CodebaseInfo())
    assert "## Change requests\n- CR-2: do X" in spec
    assert [t.id for t in new] == ["T01", "T02"] and new[1].title == "Apply change request CR-2"
    assert new[1].goal == "do X" and new[1].acs == [] and new[1].files_to_edit == []


def test_repair_once(tmp_path):
    good = json.dumps({"spec": "S2", "summary": "s", "ops": {}})
    run, _ = make_run(tmp_path, {"change": ["garbage", good]})
    spec, _ = apply_change(run, "CR-1", "x", SPEC, [], CodebaseInfo())
    assert spec == "S2"


def test_inbox_submit_poll_done_and_dropped_file(tmp_path):
    run, repo = make_run(tmp_path)
    inbox = ChangeInbox(run)
    assert inbox.submit("first") == "CR-1"
    (repo / ".factory/inbox/my note.txt").write_text("dropped", encoding="utf-8")
    assert inbox.poll() == [("CR-1", "first"), ("CR-2", "dropped")]
    assert not (repo / ".factory/inbox/my note.txt").exists()
    inbox.mark_done("CR-1")
    assert ChangeInbox(run).poll() == [("CR-2", "dropped")]
    assert submit_to_repo(repo, "from cli") == "CR-3"
    assert ChangeInbox(run).poll()[-1] == ("CR-3", "from cli")
    got = [(e["id"], e["source"]) for e in events(repo) if e["type"] == "change_request_received"]
    assert ("CR-2", "file") in got and ("CR-3", "file") in got


def test_url_poll(tmp_path):
    run, repo = make_run(tmp_path)
    now = [0.0]
    run.clock = lambda: now[0]
    inbox = ChangeInbox(run, poll_url="http://x")
    bodies = iter(["change A", "change A", OSError("down"), OSError("down"), "change B"])

    def fetch(url):
        b = next(bodies)
        if isinstance(b, Exception):
            raise b
        return b
    inbox._fetch = fetch
    seen = []
    for t in (0, 10, 31, 62, 93, 124):
        now[0] = t
        seen.append(len(inbox.poll()))
    assert seen == [1, 1, 1, 1, 1, 2]
    decisions = [e for e in events(repo) if e["type"] == "decision" and "URL poll" in e["text"]]
    assert len(decisions) == 1
