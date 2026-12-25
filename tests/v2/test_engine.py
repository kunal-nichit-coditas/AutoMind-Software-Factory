import json
import os
import shutil
import sys

import pytest

from tests.v2.fake_engine import FakeEngine
from tests.v2.fixtures import make_python_repo
from v2 import engine as engine_mod
from v2.commands import CmdResult
from v2.engine import AiderEngine, changed_files
from v2.runctx2 import RunV2
from v2.settings import ModelRole, Settings
from v2.tasks import Task

REAL_KEY = "sk-real-secret-123"


class StubProxy:
    def __init__(self, timeout=600.0):
        self.timeout = timeout

    def url_for(self, role):
        return f"http://127.0.0.1:9999/{role}/v1"

    def client_timeout(self, role):
        return self.timeout


def make_settings(edit_format="diff"):
    return Settings(models={"coder": ModelRole("http://x", "glm-5", "CODER_API_KEY", edit_format)})


def make_task(**kw):
    base = dict(id="T1", title="t", goal="g", files_to_edit=["calc.py", "new/mod.py"],
                files_to_read=["test_calc.py"], acs=["AC1"], test_expectation="")
    base.update(kw)
    return Task(**base)


def make_run(repo, settings=None):
    return RunV2.create(repo, settings or make_settings(), {}, echo=False, run_id="T")


def events(repo):
    lines = (repo / "factory-logs/events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_aider_command_flags_and_files():
    eng = AiderEngine(make_settings("whole"), StubProxy())
    cmd = eng.aider_command(make_task(), "msg.md")
    assert cmd[0] == "aider"
    assert cmd[cmd.index("--model") + 1] == "openai/glm-5"
    assert cmd[cmd.index("--edit-format") + 1] == "whole"
    assert cmd[cmd.index("--message-file") + 1] == "msg.md"
    for flag in ("--no-stream", "--no-auto-commits", "--yes-always", "--no-pretty", "--no-check-update",
                 "--analytics-disable", "--no-show-model-warnings", "--no-gitignore", "--map-tokens"):
        assert flag in cmd
    pairs = list(zip(cmd, cmd[1:]))
    assert ("--file", "calc.py") in pairs and ("--file", "new/mod.py") in pairs
    for flag in ("--input-history-file", "--chat-history-file", "--llm-history-file", "--env-file",
                 "--no-restore-chat-history", "--no-detect-urls", "--no-suggest-shell-commands"):
        assert flag in cmd
    assert ("--read", "test_calc.py") in pairs and ("--read", "factory-logs/01-codebase.md") in pairs


def test_codebase_notes_skipped_when_missing(tmp_path):
    eng = AiderEngine(make_settings(), StubProxy())
    assert "factory-logs/01-codebase.md" not in eng.aider_command(make_task(), "m", tmp_path)


def test_env_is_scrubbed(monkeypatch):
    monkeypatch.setenv("CODER_API_KEY", REAL_KEY)
    monkeypatch.setenv("GITHUB_TOKEN", REAL_KEY)
    monkeypatch.setenv("my_Secret", REAL_KEY)
    monkeypatch.setenv("HARMLESS", "ok")
    eng = AiderEngine(make_settings(), StubProxy())
    env = eng.aider_env()
    assert env["OPENAI_API_BASE"] == "http://127.0.0.1:9999/coder/v1"
    assert env["OPENAI_API_KEY"] == "via-proxy" and env["AIDER_ANALYTICS"] == "false"
    assert env["HARMLESS"] == "ok"
    assert REAL_KEY not in env.values()
    assert not [k for k in env if k not in ("OPENAI_API_KEY",) and
                any(w in k.upper() for w in ("KEY", "TOKEN", "SECRET"))]
    assert REAL_KEY not in " ".join(eng.aider_command(make_task(), "m"))


def test_missing_aider(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    repo = make_python_repo(tmp_path)
    run = make_run(repo)
    result = AiderEngine(make_settings(), StubProxy()).edit(run, make_task(), "do it")
    assert not result.ok and result.log.startswith("aider not installed: run uv tool install")
    assert any(e["type"] == "decision" and "aider not installed" in e["text"] for e in events(repo))


def test_edit_runs_subprocess_and_saves_files(tmp_path, monkeypatch):
    """With `run_args` stubbed: checks the message file, logs and the per-task attempt counter."""
    repo = make_python_repo(tmp_path)
    run = make_run(repo)
    seen = []

    def fake_run_args(args, cwd, timeout, env):
        seen.append((args, cwd, timeout, env))
        (cwd / "created.py").write_text("x = 1\n", encoding="utf-8")
        return CmdResult(True, 0, "aider output", 1.5, False)

    monkeypatch.setattr(shutil, "which", lambda name: "/bin/aider")
    monkeypatch.setattr(engine_mod, "run_args", fake_run_args)
    eng = AiderEngine(make_settings(), StubProxy())
    task = make_task(files_to_edit=["created.py"])
    r1 = eng.edit(run, task, "instructions one")
    eng.edit(run, task, "instructions two")
    assert r1.ok and r1.changed_files == ["created.py"] and r1.log == "aider output"
    args, cwd, timeout, _ = seen[0]
    assert args[0] == "/bin/aider" and cwd == repo and timeout == 600 + 120  # one request + 2 min
    message = repo / "factory-logs/aider/T1-1-message.md"
    assert message.read_text(encoding="utf-8") == "instructions one"
    assert args[args.index("--message-file") + 1] == str(message)
    assert (repo / "factory-logs/aider/T1-1.log").exists() and (repo / "factory-logs/aider/T1-2.log").exists()
    assert (repo / "factory-logs/aider/T1-2-message.md").read_text(encoding="utf-8") == "instructions two"


def test_repo_map_failure_raises(tmp_path, monkeypatch):
    run = make_run(make_python_repo(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/aider")
    monkeypatch.setattr(engine_mod, "run_args",
                        lambda *a: CmdResult(False, 1, "boom", 0.1, False))
    with pytest.raises(RuntimeError):
        AiderEngine(make_settings(), StubProxy()).repo_map(run)


def test_changed_files_untracked_and_factory_excluded(tmp_path):
    repo = make_python_repo(tmp_path)
    run = make_run(repo)
    (repo / "calc.py").write_text("changed\n", encoding="utf-8")
    (repo / "ünï.py").write_text("x\n", encoding="utf-8")
    run.save("note.md", "hidden")
    assert sorted(changed_files(repo)) == ["calc.py", "ünï.py"]


def test_fake_engine(tmp_path):
    repo = make_python_repo(tmp_path)
    run = make_run(repo)
    fake = FakeEngine({"T1": [{"a/new.py": "x = 1\n"}, {"calc.py": None}]})
    first = fake.edit(run, make_task(), "do A")
    assert first.ok and "a/new.py" in first.changed_files
    assert (repo / "a/new.py").read_text(encoding="utf-8") == "x = 1\n"
    second = fake.edit(run, make_task(), "do B")
    assert second.ok and not (repo / "calc.py").exists()
    assert not fake.edit(run, make_task(), "do C").ok
    assert fake.calls == [("T1", "do A"), ("T1", "do B"), ("T1", "do C")]
    assert fake.repo_map(run) == "FAKE MAP"


@pytest.mark.skipif(shutil.which("aider") is None or not os.environ.get("AUTOMIND_LIVE"),
                    reason="needs aider and AUTOMIND_LIVE=1")
def test_live_aider_runs(tmp_path):
    from v2.commands import run_args
    result = run_args([shutil.which("aider"), "--version"], tmp_path, 60, dict(os.environ))
    assert result.ok and "aider" in result.output.lower()


def test_changed_files_drops_aider_files(tmp_path):
    repo = make_python_repo(tmp_path)
    (repo / ".aider.chat.history.md").write_text("x", encoding="utf-8")
    (repo / ".aider.tags.cache.v4").mkdir()
    (repo / ".aider.tags.cache.v4/cache.db").write_text("x", encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "pkg/.aider.input.history").write_text("x", encoding="utf-8")
    (repo / "real.py").write_text("x", encoding="utf-8")
    assert changed_files(repo) == ["real.py"]


def test_edit_excludes_once_pins_proxy_and_cleans_up(tmp_path, monkeypatch):
    repo = make_python_repo(tmp_path)
    run = make_run(repo)
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/aider")
    monkeypatch.setattr(engine_mod, "run_args", lambda *a: CmdResult(False, 1, "failed", 0.1, False))
    eng = AiderEngine(make_settings(), StubProxy())
    task = make_task(files_to_edit=["placeholder.py", "../escape.py"])
    result = eng.edit(run, task, "x")
    eng.edit(run, task, "x")
    assert not result.ok
    exclude = (repo / ".git/info/exclude").read_text(encoding="utf-8").splitlines()
    assert exclude.count(".aider*") == 1
    env_text = (repo / "factory-logs/aider/proxy.env").read_text(encoding="utf-8")
    assert "OPENAI_API_BASE=http://127.0.0.1:9999/coder/v1" in env_text and "via-proxy" in env_text
    assert not (repo / "placeholder.py").exists()  # empty placeholder removed after failure
    assert not (tmp_path / "escape.py").exists()
    assert any("outside the repo" in e.get("text", "") for e in events(repo))


def test_agent_rule_files_found_at_package_root_and_in_agents(tmp_path):
    from v2.engine import agent_rule_files
    ui = tmp_path / "apps/web/node_modules/@acme/ui"
    (ui / "agents").mkdir(parents=True)
    (ui / "llms.txt").write_text("rules", encoding="utf-8")
    (ui / "agents/rules.md").write_text("never restyle", encoding="utf-8")
    other = tmp_path / "node_modules/plain"
    other.mkdir(parents=True)
    (other / "llms.txt").write_text("no agents folder → ignored", encoding="utf-8")
    assert agent_rule_files(tmp_path) == ["apps/web/node_modules/@acme/ui/agents/rules.md",
                                          "apps/web/node_modules/@acme/ui/llms.txt"]
    assert agent_rule_files(None) == []


# ------------------------------------------------------------------ an edit that did not really happen

USAGE = "\nTokens: 9.8k sent, 150 received.\n"
TOKEN_LIMIT = ("(Composing.)\n\nLet me write.\n\n\nModel openai/deepseek/deepseek-v4.1-flash has hit a token limit!\n"
               "Token counts below are approximate.\n")
# the end of two real replies, wrapped at 80 columns the way Aider prints them
ASKS_DEFAULTS = ("► **THINKING**\nWould you like tea?\n► **ANSWER**\n\nI've read the task. There are five blockers.\n\n"
                 "Once you answer these I'll make the change. If you'd rather I proceed now, tell\nme to use these defaults"
                 " and I will.\n" + USAGE)
ASKS_TO_ADD = ("After reviewing the code, I don't see any errors.\n\nWould you\nlike to add `tsconfig.json` to the chat "
               "so I can verify it?\n" + USAGE)
NOTHING_NEEDED = ("► **THINKING**\nShould I ask? Could you confirm?\n► **ANSWER**\n\ncalc.py already has `mul` and its test, "
                  "so no change is needed. Let me know if you need anything else.\n" + USAGE)


def scripted_edits(tmp_path, monkeypatch, steps, edit_format="whole", proxy=None):
    """An AiderEngine whose `aider` is a list of `(log, {path: content})` steps; returns (engine, run, repo, argvs)."""
    repo = make_python_repo(tmp_path)
    settings = make_settings(edit_format)
    run, todo, argvs = make_run(repo, settings), list(steps), []

    def fake_run_args(args, cwd, timeout, env):
        argvs.append(args)
        log, files = todo.pop(0)
        for rel, text in files.items():
            (cwd / rel).write_text(text, encoding="utf-8")
        return CmdResult(True, 0, log, 0.1, False)

    monkeypatch.setattr(shutil, "which", lambda name: "/bin/aider")
    monkeypatch.setattr(engine_mod, "run_args", fake_run_args)
    return AiderEngine(settings, proxy or StubProxy()), run, repo, argvs


def test_unfilled_placeholders_are_removed_even_when_aider_exits_ok(tmp_path, monkeypatch):
    eng, run, repo, _ = scripted_edits(tmp_path, monkeypatch, [(TOKEN_LIMIT, {})])
    result = eng.edit(run, make_task(files_to_edit=["new/deep/a.py", "new/b.py", "calc.py"]), "x")
    assert result.ok and result.truncated and not result.asked_questions and not result.clean
    assert result.changed_files == []
    assert not (repo / "new").exists()  # the folders made for the placeholders are gone too


def test_filled_files_stay_and_existing_folders_are_kept(tmp_path, monkeypatch):
    eng, run, repo, _ = scripted_edits(tmp_path, monkeypatch, [("Applied edit" + USAGE, {"new/a.py": "x = 1\n"})])
    (repo / "kept").mkdir()
    task = make_task(files_to_edit=["new/a.py", "new/__init__.py", "new/b.py", "kept/c.py"])
    result = eng.edit(run, task, "x")
    assert result.clean and sorted(result.changed_files) == ["new/__init__.py", "new/a.py"]
    assert not (repo / "new/b.py").exists() and (repo / "kept").is_dir()


def test_marker_placeholders_alone_are_not_a_change(tmp_path, monkeypatch):
    eng, run, repo, _ = scripted_edits(tmp_path, monkeypatch, [(TOKEN_LIMIT, {})])
    assert eng.edit(run, make_task(files_to_edit=["pkg/__init__.py"]), "x").changed_files == []
    assert not (repo / "pkg").exists()


@pytest.mark.parametrize("log, asked", [(ASKS_DEFAULTS, True), (ASKS_TO_ADD, True), (NOTHING_NEEDED, False)])
def test_a_reply_that_asks_instead_of_editing_is_recognised(tmp_path, monkeypatch, log, asked):
    eng, run, _, _ = scripted_edits(tmp_path, monkeypatch, [(log, {})])
    result = eng.edit(run, make_task(), "x")
    assert result.asked_questions is asked and result.clean is not asked


def test_questions_do_not_matter_when_files_were_changed(tmp_path, monkeypatch):
    eng, run, _, _ = scripted_edits(tmp_path, monkeypatch, [(ASKS_TO_ADD, {"calc.py": "x = 1\n"})])
    assert eng.edit(run, make_task(), "x").clean


def test_questions_count_when_only_an_earlier_attempt_changed_files(tmp_path, monkeypatch):
    eng, run, _, _ = scripted_edits(tmp_path, monkeypatch, [("ok" + USAGE, {"calc.py": "x = 1\n"}), (ASKS_TO_ADD, {})])
    assert eng.edit(run, make_task(), "x").clean
    second = eng.edit(run, make_task(), "x")
    assert second.asked_questions and second.changed_files == ["calc.py"]


@pytest.mark.parametrize("log", ["litellm.APIError: down", "Empty response received from LLM.\nTokens: 9k sent, 0 received.",
                                 "Sure." + USAGE + "Only 3 reflections allowed, stopping."])
def test_a_run_without_a_usable_reply_is_not_clean(tmp_path, monkeypatch, log):
    eng, run, _, _ = scripted_edits(tmp_path, monkeypatch, [(log, {})])
    assert not eng.edit(run, make_task(), "x").clean


def test_the_attempt_after_a_truncated_one_differs(tmp_path, monkeypatch):
    class BackupProxy(StubProxy):
        def __init__(self):
            super().__init__()
            self.moved = []

        def use_backup(self, role):
            self.moved.append(role)
            return "backup-1"

    proxy, done = BackupProxy(), ("ok" + USAGE, {"calc.py": "x = 1\n"})
    eng, run, repo, argvs = scripted_edits(tmp_path, monkeypatch, [(TOKEN_LIMIT, {}), done, done], proxy=proxy)
    eng.edit(run, make_task(), "x")
    assert proxy.moved == []  # nothing moves until there is a next attempt
    eng.edit(run, make_task(), "x")
    eng.edit(run, make_task(id="T2"), "x")  # another task keeps the configured format
    assert [a[a.index("--edit-format") + 1] for a in argvs] == ["whole", "diff", "whole"]
    assert proxy.moved == ["coder"]
    texts = [e["text"] for e in events(repo) if e["type"] == "decision"]
    assert any("T1" in t and "whole → diff" in t and "backup-1" in t for t in texts)


def test_truncation_without_use_backup_on_the_proxy(tmp_path, monkeypatch):
    done = ("ok" + USAGE, {"calc.py": "x = 1\n"})
    eng, run, _, argvs = scripted_edits(tmp_path, monkeypatch, [(TOKEN_LIMIT, {}), done], edit_format="diff")
    eng.edit(run, make_task(), "x")
    assert eng.edit(run, make_task(), "x").clean
    assert argvs[1][argvs[1].index("--edit-format") + 1] == "diff"
