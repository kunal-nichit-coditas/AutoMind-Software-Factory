import subprocess
from pathlib import Path

import pytest

from tests.v2.fake_github import FakeGitHub
from v2 import repo as r


def sh(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    sh(d, "init", "-b", "main")
    sh(d, "config", "user.name", "T")
    sh(d, "config", "user.email", "t@example.com")
    (d / "a.txt").write_text("one\n", encoding="utf-8")
    (d / "keep.txt").write_text("keep\n", encoding="utf-8")
    sh(d, "add", "-A")
    sh(d, "commit", "-m", "init")
    return d


def with_origin(work, tmp_path):
    bare = tmp_path / "origin.git"
    sh(tmp_path, "init", "--bare", "-b", "main", str(bare))
    sh(work, "remote", "add", "origin", str(bare))
    sh(work, "push", "-u", "origin", "main")


def test_git_error_has_command_and_stderr(work):
    with pytest.raises(r.GitError) as e:
        r.git(["checkout", "nope"], work)
    assert "checkout nope" in str(e.value)


def test_prepare_workspace_local_and_non_repo(work, tmp_path):
    assert r.prepare_workspace(str(work), False, tmp_path / "ws") == work.resolve()
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(r.GitError):
        r.prepare_workspace(str(plain), False, tmp_path / "ws")


def test_prepare_workspace_clones_url(work, tmp_path):
    bare = tmp_path / "o.git"
    sh(tmp_path, "clone", "--bare", str(work), str(bare))
    dest = r.prepare_workspace(bare.as_uri(), False, tmp_path / "ws")
    assert dest.name == "o"
    assert (dest / "a.txt").exists()


def test_default_branch(work, tmp_path):
    assert r.default_branch(work) == "main"
    with_origin(work, tmp_path)
    assert r.default_branch(work) == "main"


def test_branch_commit_changes_diff_count(work):
    r.start_branch(work, "automind/task-01-x", "main")
    assert r.commit_all(work, "nothing") is None
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    (work / "a.txt").write_text("two\n", encoding="utf-8")
    sha = r.commit_all(work, "feat(task-01): b")
    assert sha and len(sha) == 40
    assert sorted(r.changed_files(work, "main")) == ["a.txt", "b.txt"]
    assert "+two" in r.diff(work, "main")
    assert len(r.diff(work, "main", max_chars=10)) < 80
    assert r.commit_count(work, "main") == 1
    msg = r.git(["log", "-1", "--format=%B"], work)
    assert msg.endswith("Co-Authored-By: AutoMind Factory <automind@localhost>")


def test_commit_all_never_stages_env(work):
    (work / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (work / "c.txt").write_text("c\n", encoding="utf-8")
    r.commit_all(work, "feat: c")
    assert ".env" not in r.git(["ls-files"], work)
    assert r.commit_all(work, "again") is None


def test_commit_without_identity_uses_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "nogitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "nogitconfig"))
    d = tmp_path / "anon"
    d.mkdir()
    sh(d, "init", "-b", "main")
    (d / "f").write_text("x", encoding="utf-8")
    assert r.commit_all(d, "feat: x")
    assert r.git(["log", "-1", "--format=%ae"], d) == "automind@localhost"


def test_merge_local_creates_merge_commit(work):
    r.start_branch(work, "feat", "main")
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    r.commit_all(work, "feat: b")
    sha = r.merge_local(work, "feat", "main", "merge feat")
    assert r.current_branch(work) == "main"
    assert len(r.git(["rev-list", "--parents", "-1", sha], work).split()) == 3  # sha + 2 parents


def test_revert_paths(work):
    r.start_branch(work, "feat", "main")
    (work / "a.txt").write_text("changed\n", encoding="utf-8")
    (work / "new.txt").write_text("new\n", encoding="utf-8")
    r.commit_all(work, "feat: stuff")
    r.revert_paths(work, "main", ["a.txt", "new.txt"])
    assert (work / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert not (work / "new.txt").exists()
    r.commit_all(work, "chore: revert")
    assert r.changed_files(work, "main") == []


def test_integrate_local(work):
    r.start_branch(work, "feat", "main")
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    r.commit_all(work, "feat: b")
    out = r.integrate(work, "feat", "main", "Merge feat", "body", None)
    assert out["mode"] == "local" and out["pr_url"] is None and out["merged"] is True
    assert out["sha"] == r.git(["rev-parse", "HEAD"], work)


def test_integrate_unavailable_github_falls_back_to_local(work):
    r.start_branch(work, "feat", "main")
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    r.commit_all(work, "feat: b")
    out = r.integrate(work, "feat", "main", "t", "b", FakeGitHub(is_available=False))
    assert out["mode"] == "local"


def test_integrate_pr_flow(work, tmp_path):
    with_origin(work, tmp_path)
    r.start_branch(work, "feat", "main")
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    r.commit_all(work, "feat: b")
    gh = FakeGitHub(merge_result=True)
    out = r.integrate(work, "feat", "main", "Title", "Body", gh)
    assert out["mode"] == "pr" and out["merged"] and not out["pr_open"]
    assert out["pr_url"].endswith("/pull/1")
    assert gh.calls[1:4] == [("push", "main"), ("push", "feat"),
                             ("open_pr", "feat", "main", "Title", "Body")]
    assert gh.calls[-1][0] == "merge_pr"
    assert (work / "b.txt").exists() and r.current_branch(work) == "main"
    remote_main = r.git(["rev-parse", "main"], tmp_path / "origin.git")
    assert out["sha"] == remote_main == r.git(["rev-parse", "HEAD"], work)


def test_integrate_falls_back_when_pr_path_raises(work):
    class Broken(FakeGitHub):
        def open_pr(self, *a, **k):
            raise r.GitError("gh pr create failed: no base")

    r.start_branch(work, "feat", "main")
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    r.commit_all(work, "feat: b")
    out = r.integrate(work, "feat", "main", "T", "B", Broken())
    assert out["mode"] == "local-fallback" and "no base" in out["error"]
    assert (work / "b.txt").exists()


def test_commit_all_excludes_nested_env_files(work):
    (work / "sub").mkdir()
    for name in ["sub/.env", ".env.local", "sub/.env.prod", "sub/ok.txt"]:
        (work / name).write_text("x\n", encoding="utf-8")
    r.commit_all(work, "feat: x")
    tracked = r.git(["ls-files"], work).splitlines()
    assert "sub/ok.txt" in tracked
    assert not [t for t in tracked if ".env" in t]


def test_revert_paths_rejects_outside_repo(work):
    with pytest.raises(r.GitError):
        r.revert_paths(work, "main", ["../evil.txt"])


def test_integrate_blocked_merge_keeps_pr_open_and_merges_locally(work):
    r.start_branch(work, "feat", "main")
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    r.commit_all(work, "feat: b")
    out = r.integrate(work, "feat", "main", "Title", "Body", FakeGitHub(merge_result=False))
    assert out["pr_open"] is True and out["merged"] is False and out["pr_url"]
    assert (work / "b.txt").exists()


def test_github_available_via_patched_runner(work, tmp_path, monkeypatch):
    gh = r.GitHub()
    assert gh.available(work) is False  # no origin
    sh(work, "remote", "add", "origin", "https://github.com/o/n.git")
    ok = subprocess.CompletedProcess([], 0, "", "")
    bad = subprocess.CompletedProcess([], 1, "", "not logged in")
    real = r._run
    monkeypatch.setattr(r, "_run", lambda cmd, cwd, t: ok if cmd[0] == "gh" else real(cmd, cwd, t))
    assert gh.available(work) is True
    monkeypatch.setattr(r, "_run", lambda cmd, cwd, t: bad if cmd[0] == "gh" else real(cmd, cwd, t))
    assert gh.available(work) is False
    assert r._slug(work) == "o/n"


def test_github_commands_use_body_file(work, monkeypatch):
    sh(work, "remote", "add", "origin", "git@github.com:o/n.git")
    seen = []

    def fake(cmd, cwd, t):
        if cmd[0] == "gh":
            seen.append(cmd)
            if "--body-file" in cmd:
                assert Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8") == "BODY"
            return subprocess.CompletedProcess(cmd, 0, "warn\nhttps://github.com/o/n/pull/7\n", "")
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)

    monkeypatch.setattr(r, "_run", fake)
    gh = r.GitHub()
    assert gh.open_pr(work, "feat", "main", "T", "BODY") == "https://github.com/o/n/pull/7"
    assert "--repo" in seen[0] and "o/n" in seen[0]
    assert seen[0][seen[0].index("--head") + 1] == "feat"
    assert seen[0][seen[0].index("--base") + 1] == "main"
    assert not Path(seen[0][seen[0].index("--body-file") + 1]).exists()
    assert gh.merge_pr(work, "https://github.com/o/n/pull/7") is True
    gh.comment(work, "https://github.com/o/n/pull/7", "BODY")
    monkeypatch.setattr(r, "_run", lambda cmd, cwd, t: subprocess.CompletedProcess(cmd, 1, "", "blocked"))
    assert gh.merge_pr(work, "u") is False
    assert "blocked" in gh.last_error


def test_commit_all_with_gitignored_env_and_excluded_paths(work):
    (work / ".gitignore").write_text(".env\n", encoding="utf-8")
    (work / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (work / ".env.local").write_text("SECRET=2\n", encoding="utf-8")
    (work / "logs").mkdir()
    (work / "logs/events.jsonl").write_text("{}\n", encoding="utf-8")
    (work / "a.txt").write_text("two\n", encoding="utf-8")
    assert r.commit_all(work, "feat: change", exclude=["logs/events.jsonl"])
    committed = r.git(["show", "--name-only", "--format=", "HEAD"], work).splitlines()
    assert sorted(committed) == [".gitignore", "a.txt"]


def test_env_files_never_reach_git_objects(work):
    (work / ".gitignore").write_text(".env\n", encoding="utf-8")
    secrets = {".env": "SECRET=ignored\n", ".env.local": "SECRET=local-only\n",
               "sub/.env.prod": "SECRET=prod-only\n"}
    for rel, text in secrets.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text, encoding="utf-8")
    (work / "a.txt").unlink()  # deletions are still staged
    (work / "new dir").mkdir()
    (work / "new dir/b[1].txt").write_text("b\n", encoding="utf-8")  # spaces and glob characters
    assert r.commit_all(work, "feat: change")
    committed = r.git(["-c", "core.quotepath=false", "show", "--name-status", "--format=", "HEAD"], work)
    assert sorted(committed.splitlines()) == ["A\t.gitignore", "A\tnew dir/b[1].txt", "D\ta.txt"]
    for rel in secrets:
        blob = r.git(["hash-object", rel], work)
        assert r._run(["git", "cat-file", "-e", blob], work, 30).returncode != 0, rel


def test_commit_all_skips_when_only_env_files_changed(work):
    (work / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
    assert r.commit_all(work, "nothing") is None


def test_commit_paths_commits_only_its_folders_never_env(work):
    (work / "factory-logs").mkdir()
    (work / "factory-logs/notes.md").write_text("n\n", encoding="utf-8")
    (work / "factory-logs/.env").write_text("SECRET=1\n", encoding="utf-8")
    (work / "factory-logs/log.jsonl").write_text("{}\n", encoding="utf-8")
    (work / "other.txt").write_text("not mine\n", encoding="utf-8")
    assert r.commit_paths(work, ["factory-logs"], "chore: notes") is not None
    tracked = r.git(["ls-files"], work).splitlines()
    assert "factory-logs/notes.md" in tracked and "factory-logs/log.jsonl" in tracked
    assert "factory-logs/.env" not in tracked and "other.txt" not in tracked
    assert r.commit_paths(work, ["factory-logs"], "chore: again") is None


def test_prepare_workspace_never_reads_the_repo_as_an_option(tmp_path, monkeypatch):
    import v2.repo as repo_module
    calls = []
    monkeypatch.setattr(repo_module, "_checked", lambda cmd, *rest: calls.append(cmd) or "")
    with pytest.raises(repo_module.GitError):
        repo_module.prepare_workspace("--upload-pack=evil", False, tmp_path / "ws")
    with pytest.raises(repo_module.GitError):
        repo_module.prepare_workspace("-x", True, tmp_path / "ws")
    assert calls == []
    repo_module.prepare_workspace("https://example.com/o/r.git", False, tmp_path / "ws")
    assert calls[0][:3] == ["git", "clone", "--"] and calls[0][3] == "https://example.com/o/r.git"


def test_factory_base_is_the_parent_of_the_factorys_first_commit(tmp_path):
    from tests.v2.fixtures import make_python_repo
    from v2.repo import commit_paths, factory_base, git
    repo = make_python_repo(tmp_path)
    start = git(["rev-parse", "HEAD"], repo)
    assert factory_base(repo, "fallback") == "fallback"  # no factory commit yet
    (repo / "a.txt").write_text("a", encoding="utf-8")
    commit_paths(repo, ["a.txt"], "feat: a")
    (repo / "b.txt").write_text("b", encoding="utf-8")
    commit_paths(repo, ["b.txt"], "feat: b")
    assert factory_base(repo, "fallback") == start
