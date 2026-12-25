"""integrate(): squash merges, CI checks, remote branch clean-up and push retries. Local bare remotes only."""
import json
import subprocess

import pytest

from tests.v2.fake_github import FakeGitHub
from tests.v2.test_repo import sh, with_origin, work  # noqa: F401 (work is a fixture)
from v2 import repo as r

URL = "https://github.com/o/n/pull/7"


def add_branch(work, name="feat", files=None, commits=1):
    r.start_branch(work, name, "main")
    for n in range(commits):
        for path, text in (files or {"b.txt": "b\n"}).items():
            (work / path).write_text(text + "x\n" * n, encoding="utf-8")
        assert r.commit_all(work, f"wip {n}")


def subjects(repo, ref="main"):
    return r.git(["log", "--format=%s", ref], repo).splitlines()


def assert_clean_on_main(work):
    assert r.current_branch(work) == "main"
    assert r.git(["status", "--porcelain"], work) == ""


def push_from_elsewhere(tmp_path, path="other.txt", text="other\n"):
    clone = tmp_path / "elsewhere"
    sh(tmp_path, "clone", str(tmp_path / "origin.git"), str(clone))
    (clone / path).write_text(text, encoding="utf-8")
    r.commit_all(clone, "someone else")
    sh(clone, "push", "origin", "main")


# --- squash ----------------------------------------------------------------

def test_local_squash_is_one_factory_commit(work):
    add_branch(work, commits=3)
    out = r.integrate(work, "feat", "main", "feat(task-01): b", "body", None)
    assert subjects(work) == ["feat(task-01): b", "init"]
    assert r.git(["log", "-1", "--format=%an|%B"], work) == f"AutoMind Factory|feat(task-01): b\n\n{r.TRAILER}"
    assert out == {"mode": "local", "pr_url": None, "merged": True, "pr_open": False,
                   "sha": r.git(["rev-parse", "main"], work)}
    assert_clean_on_main(work)


def test_squash_false_keeps_the_merge_commit(work):
    add_branch(work)
    r.integrate(work, "feat", "main", "T", "B", None, squash=False)
    assert len(r.git(["rev-list", "--parents", "-1", "HEAD"], work).split()) == 3


@pytest.mark.parametrize("value", ["false", "only"])
def test_squash_ignores_the_users_merge_ff_setting(work, value):
    sh(work, "config", "merge.ff", value)
    add_branch(work)
    sh(work, "checkout", "main")
    (work / "a.txt").write_text("moved on\n", encoding="utf-8")
    r.commit_all(work, "main moved")
    r.integrate(work, "feat", "main", "T", "B", None)
    assert subjects(work) == ["T", "main moved", "init"]


def test_squash_conflict_raises_and_leaves_the_target_clean(work):
    add_branch(work, files={"a.txt": "theirs\n", "new.txt": "n\n"})
    sh(work, "checkout", "main")
    (work / "a.txt").write_text("ours\n", encoding="utf-8")
    head = r.commit_all(work, "ours")
    with pytest.raises(r.GitError):
        r.integrate(work, "feat", "main", "T", "B", None)
    assert_clean_on_main(work)
    assert r.git(["rev-parse", "HEAD"], work) == head
    assert (work / "a.txt").read_text(encoding="utf-8") == "ours\n" and not (work / "new.txt").exists()


def test_empty_squash_adds_no_commit(work):
    add_branch(work)
    r.revert_paths(work, "main", ["b.txt"])
    r.commit_all(work, "undo")
    out = r.integrate(work, "feat", "main", "T", "B", None)
    assert out["merged"] and subjects(work) == ["init"]
    assert_clean_on_main(work)


def test_two_pr_squashes_in_a_row_then_factory_base(work, tmp_path):
    with_origin(work, tmp_path)
    start = r.git(["rev-parse", "HEAD"], work)
    for name in ("one", "two"):
        add_branch(work, name, {f"{name}.txt": "x\n"}, commits=2)
        out = r.integrate(work, name, "main", f"feat: {name}", "B", FakeGitHub())
        assert out["mode"] == "pr" and "error" not in out
        sh(work, "branch", "-D", name)
    assert subjects(work) == subjects(tmp_path / "origin.git") == ["feat: two", "feat: one", "init"]
    assert set(r.git(["log", "-2", "--format=%an"], work).split()) == {"octocat"}
    assert r.factory_base(work, "fallback") == start


def test_factory_base_finds_a_squash_commit_older_than_the_factorys_own(work):
    start = r.git(["rev-parse", "HEAD"], work)
    for text, trailer in (("1", "Co-authored-by: AutoMind Factory <automind@localhost>"), ("2", "")):
        (work / "a.txt").write_text(text, encoding="utf-8")
        sh(work, "commit", "-am", f"step {text}\n\n{trailer}")
    (work / "a.txt").write_text("3", encoding="utf-8")
    r.commit_all(work, "factory")
    assert r.factory_base(work, "fallback") == start


# --- CI outcomes in integrate ----------------------------------------------

@pytest.mark.parametrize("checks", ["passed", "none"])
def test_checks_are_awaited_before_the_merge(work, checks):
    add_branch(work)
    gh = FakeGitHub(checks=checks)
    out = r.integrate(work, "feat", "main", "T", "B", gh, checks_timeout_s=30)
    assert [c[0] for c in gh.calls[-2:]] == ["wait_for_checks", "merge_pr"] and gh.calls[-2][2] == 30
    assert out["merged"] and "error" not in out


def test_failed_checks_merge_nothing_and_close_the_pr(work, tmp_path):
    with_origin(work, tmp_path)
    add_branch(work)
    gh = FakeGitHub(checks="failed")
    with pytest.raises(r.ChecksFailed) as e:
        r.integrate(work, "feat", "main", "T", "B", gh)
    assert "build" in str(e.value) and "boom" in str(e.value)
    assert e.value.checks == ["build"] and e.value.log and e.value.pr_url.endswith("/pull/1")
    assert [c[0] for c in gh.calls[-2:]] == ["comment", "close_pr"]
    assert "build" in gh.calls[-2][2] and "boom" in gh.calls[-2][2]
    assert subjects(work) == subjects(tmp_path / "origin.git") == ["init"]
    assert_clean_on_main(work)


def test_failed_checks_still_raise_when_comment_and_close_fail(work):
    class Mute(FakeGitHub):
        def comment(self, *a):
            raise r.GitError("no comment")

        def close_pr(self, *a):
            raise r.GitError("no close")

    add_branch(work)
    with pytest.raises(r.ChecksFailed):
        r.integrate(work, "feat", "main", "T", "B", Mute(checks="failed"))
    assert_clean_on_main(work)


def test_merge_blocked_by_failing_checks_is_not_merged_locally(work):
    add_branch(work)
    gh = FakeGitHub(merge_result=False, checks="failed")
    with pytest.raises(r.ChecksFailed):
        r.integrate(work, "feat", "main", "T", "B", gh, wait_for_checks=False)
    assert ("wait_for_checks", "https://github.com/fake/repo/pull/1", 0) in gh.calls
    assert subjects(work) == ["init"]


def test_checks_timeout_merges_and_says_so(work):
    add_branch(work)
    out = r.integrate(work, "feat", "main", "T", "B", FakeGitHub(checks="timeout"))
    assert out["merged"] and "not verified by CI" in out["error"]


def test_blocked_for_another_reason_merges_locally_and_keeps_the_branch(work, tmp_path):
    with_origin(work, tmp_path)
    add_branch(work, commits=2)
    out = r.integrate(work, "feat", "main", "T", "B", FakeGitHub(merge_result=False, checks="passed"))
    assert out["pr_open"] and out["error"] == "blocked by fake"
    assert subjects(work) == ["T", "init"]
    assert "feat" in r.git(["branch", "--format=%(refname:short)"], tmp_path / "origin.git").split()


# --- remote branches and pushes --------------------------------------------

def test_remote_branch_is_deleted_after_a_pr_merge(work, tmp_path):
    with_origin(work, tmp_path)
    add_branch(work)
    r.integrate(work, "feat", "main", "T", "B", FakeGitHub())
    assert r.git(["branch", "--format=%(refname:short)"], tmp_path / "origin.git").split() == ["main"]


def test_default_and_target_branches_are_never_deleted(work, tmp_path):
    with_origin(work, tmp_path)
    sh(work, "remote", "set-head", "origin", "main")
    r.start_branch(work, "release", "main")
    r._delete_remote_branch(work, "main", "release")
    sh(work, "push", "origin", "release")
    r._delete_remote_branch(work, "release", "release")
    assert r.git(["branch", "--format=%(refname:short)"], tmp_path / "origin.git").split() == ["main", "release"]


@pytest.mark.parametrize("squash", [True, False])
def test_local_push_syncs_once_when_origin_moved(work, tmp_path, squash):
    with_origin(work, tmp_path)
    push_from_elsewhere(tmp_path)
    add_branch(work)
    out = r.integrate(work, "feat", "main", "T", "B", None, squash=squash)
    assert "error" not in out
    assert out["sha"] == r.git(["rev-parse", "main"], tmp_path / "origin.git")
    assert subjects(work)[0] == "T" and "someone else" in subjects(work)
    assert_clean_on_main(work)


def test_sync_conflict_is_reported_and_leaves_the_repo_clean(work, tmp_path):
    with_origin(work, tmp_path)
    push_from_elsewhere(tmp_path, "b.txt", "theirs\n")
    add_branch(work)
    out = r.integrate(work, "feat", "main", "T", "B", None)
    assert "fetch first" in out["error"] and "sync with origin failed" in out["error"]
    assert subjects(work) == ["T", "init"]
    assert_clean_on_main(work)


def test_other_push_failures_are_reported_without_a_sync(work, tmp_path, monkeypatch):
    sh(work, "remote", "add", "origin", str(tmp_path / "missing.git"))
    add_branch(work)
    seen, real = [], r._run
    monkeypatch.setattr(r, "_run", lambda cmd, cwd, t: seen.append(cmd) or real(cmd, cwd, t))
    out = r.integrate(work, "feat", "main", "T", "B", None)
    assert out["merged"] and out["error"].startswith("push failed")
    assert len([c for c in seen if "push" in c]) == 1 and not [c for c in seen if "fetch" in c]
    assert not [c for c in seen if "--force" in c or "-f" in c]


# --- the gh wrapper --------------------------------------------------------

def check(bucket, name="build", link=""):
    return {"name": name, "state": bucket.upper(), "bucket": bucket, "link": link}


class Gh:
    """GitHub with a scripted `gh pr checks` (the last answer repeats) and a clock that only sleep moves."""

    def __init__(self, monkeypatch, *answers):
        self.answers, self.now, self.polls, self.cmds = list(answers), 0.0, 0, []
        self.log = subprocess.CompletedProcess([], 0, "log line", "")
        real = r._run
        monkeypatch.setattr(r, "_run", lambda cmd, cwd, t: self.run(cmd) if cmd[0] == "gh" else real(cmd, cwd, t))
        self.gh = r.GitHub(sleep=self.sleep, clock=lambda: self.now)

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds

    def run(self, cmd):
        self.cmds.append(cmd)
        if cmd[1:3] != ["pr", "checks"]:
            return self.log
        self.polls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if answer == []:
            return subprocess.CompletedProcess(cmd, 1, "", "no checks reported on the 'feat' branch")
        if answer is None:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), "")


def add_workflow(work):
    (work / ".github/workflows").mkdir(parents=True)
    (work / ".github/workflows/ci.yml").write_text("on: pull_request\n", encoding="utf-8")
    r.commit_all(work, "ci")


def test_wait_passes_after_pending(work, monkeypatch):
    fake = Gh(monkeypatch, [check("pending")], [check("pass"), check("skipping", "docs")])
    assert fake.gh.wait_for_checks(work, URL, 900) == "passed"
    assert fake.cmds[0] == ["gh", "pr", "checks", URL, "--json", "name,state,bucket,link"]
    assert fake.now == 20  # pending, passed, passed again


def test_wait_sees_a_job_that_registers_late(work, monkeypatch):
    late = [check("pass"), check("fail", "deploy")]
    fake = Gh(monkeypatch, [check("pass")], late)
    assert fake.gh.wait_for_checks(work, URL, 900) == "failed"
    assert [c["name"] for c in fake.gh.failed_checks] == ["deploy"]


def test_wait_without_workflows_is_short(work, monkeypatch):
    fake = Gh(monkeypatch, [])
    assert fake.gh.wait_for_checks(work, URL, 900) == "none"
    assert fake.now == r.NO_WORKFLOWS_GRACE_S


def test_wait_with_workflows_gives_ci_time_to_register(work, monkeypatch):
    add_workflow(work)
    fake = Gh(monkeypatch, [], [], [check("pass")])
    assert fake.gh.wait_for_checks(work, URL, 900) == "passed"
    fake = Gh(monkeypatch, [])
    assert fake.gh.wait_for_checks(work, URL, 900, branch="main") == "none"
    assert fake.now == r.CHECKS_GRACE_S


def test_wait_failure_lets_the_other_jobs_finish_but_not_for_long(work, monkeypatch):
    red = check("fail")
    fake = Gh(monkeypatch, [red, check("pending", "e2e")], [red, check("cancel", "e2e")])
    assert fake.gh.wait_for_checks(work, URL, 900) == "failed"
    assert fake.now == 10 and len(fake.gh.failed_checks) == 2
    fake = Gh(monkeypatch, [red, check("pending", "e2e")])
    assert fake.gh.wait_for_checks(work, URL, 900) == "failed"
    assert fake.now == r.CHECKS_SETTLE_S


def test_wait_times_out(work, monkeypatch):
    fake = Gh(monkeypatch, [check("pending")])
    assert fake.gh.wait_for_checks(work, URL, 25) == "timeout"
    assert fake.now == 25


def test_wait_survives_a_hiccup_but_not_a_broken_gh(work, monkeypatch):
    fake = Gh(monkeypatch, None, [check("pass")])
    assert fake.gh.wait_for_checks(work, URL, 900) == "passed"
    fake = Gh(monkeypatch, None)
    assert fake.gh.wait_for_checks(work, URL, 900) == "timeout"
    assert fake.polls == r.CHECKS_MAX_ERRORS


@pytest.mark.parametrize("answer, expected", [([check("pass")], "passed"), ([check("fail")], "failed"),
                                              ([check("pending")], "timeout"), ([], "none")])
def test_wait_with_no_time_looks_once(work, monkeypatch, answer, expected):
    fake = Gh(monkeypatch, answer)
    assert fake.gh.wait_for_checks(work, URL, 0) == expected
    assert fake.polls == 1 and fake.now == 0


def test_failure_log_is_the_bounded_tail_of_the_failed_job(work, monkeypatch):
    sh(work, "remote", "add", "origin", "https://github.com/o/n.git")
    link = "https://github.com/o/n/actions/runs/12/job/34"
    fake = Gh(monkeypatch, [check("fail", "vercel", "https://vercel.com/x"), check("fail", link=link)])
    fake.gh.wait_for_checks(work, URL, 900)
    fake.log = subprocess.CompletedProcess([], 0, "x" * 5000 + "\x1b[31mERROR\x1b[0m end", "")
    log = fake.gh.failure_log(work)
    assert log.endswith("xERROR end") and len(log) == r.FAILURE_LOG_CHARS
    assert fake.cmds[-1] == ["gh", "run", "view", "--job", "34", "--log-failed", "--repo", "o/n"]
    fake.log = subprocess.CompletedProcess([], 1, "", "still in progress")
    assert fake.gh.failure_log(work) == ""


def test_merge_pr_squashes_with_title_and_trailer(work, monkeypatch):
    fake = Gh(monkeypatch, [])
    assert fake.gh.merge_pr(work, URL, squash=True, subject="feat: b")
    assert fake.gh.merge_pr(work, URL)
    fake.gh.close_pr(work, URL)
    assert fake.cmds == [["gh", "pr", "merge", URL, "--squash", "--subject", "feat: b", "--body", r.TRAILER],
                         ["gh", "pr", "merge", URL, "--merge"], ["gh", "pr", "close", URL]]
