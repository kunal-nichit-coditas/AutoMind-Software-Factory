"""Tests for the project standards pack: parser, detection, the gate, prompts, REPORT, unique run ids."""
import json
import subprocess

import config
from tests.fakes import FakeLLM
from tests.v2.fixtures import _commit_repo, make_node_repo, make_python_repo
from tests.v2.taskloop_helpers import MUL_CODE, MUL_TEST, decisions, head, make_info, make_run, make_task, write
from v2.repo import git
from v2.runctx2 import RunV2
from v2.settings import Settings, load_settings
from v2.stations.deliver import build_report
from v2.stations.gates import run_gates
from v2.stations import review2
from v2.stations.review2 import review_task
from v2.stations.scout import scout
from v2.standards import (Standard, detect_applicable, find_violations, load_standards, parse_standard,
                          standards_dir)
from v2.taskloop import build_instructions

DOC = """---
id: demo
title: "Demo, standard"
applies_when_files: ["*.py", 'package.json']
applies_when_text: [login, "sign-in"]
violation_deps: []
required_text: ["demo.example.org"]
---
Use the demo way.
"""


def make_dir(tmp_path, **files):
    folder = tmp_path / "stds"
    folder.mkdir()
    for name, text in files.items():
        (folder / f"{name}.md").write_text(text, encoding="utf-8", newline="\n")
    return folder


def settings_for(folder, **over) -> Settings:
    s = Settings()
    s.standards.dir = str(folder)
    for key, value in over.items():
        setattr(s.standards, key, value)
    return s


def node_login_repo(tmp_path, extra=None):
    files = {"package.json": '{"name": "app", "dependencies": {"react": "18"}}\n',
             "src/login.js": "export const login = () => fetch('/login');\n"}
    files.update(extra or {})
    return _commit_repo(tmp_path / "loginrepo", files)


# ------------------------------------------------------------------ parser

def test_parse_standard_lists_quotes_and_body():
    std = parse_standard(DOC)
    assert std.id == "demo" and std.title == "Demo, standard"
    assert std.applies_when_files == ["*.py", "package.json"]
    assert std.applies_when_text == ["login", "sign-in"]
    assert std.violation_deps == [] and std.required_text == ["demo.example.org"]
    assert std.guidance == "Use the demo way."


def test_parse_standard_rejects_missing_front_matter_or_id():
    assert parse_standard("just text\n") is None
    assert parse_standard("---\ntitle: x\n---\nbody\n") is None


def test_guidance_is_capped():
    std = parse_standard("---\nid: a\n---\n" + "x" * 9000)
    assert len(std.guidance) == 4000


def test_load_standards_skips_bad_files_with_a_decision(tmp_path):
    run, repo, _ = make_run(tmp_path)
    folder = make_dir(tmp_path, good=DOC, bad="no front matter here\n")
    found = load_standards(folder, run.log)
    assert [s.id for s in found] == ["demo"]
    assert "bad.md" in decisions(repo) and "skipped" in decisions(repo)
    assert load_standards(tmp_path / "missing") == []


def test_shipped_standards_parse():
    found = {s.id: s for s in load_standards(config.ROOT / "standards")}
    assert set(found) == {"potato-auth", "sunset-ui"}
    assert "potato.coditas.org" in found["potato-auth"].required_text
    assert "@mui/material" in found["sunset-ui"].violation_deps
    assert "Login with Coditas" in found["potato-auth"].guidance


def test_standards_dir_is_relative_to_the_factory_root(tmp_path):
    assert standards_dir(Settings()) == config.ROOT / "standards"
    assert standards_dir(settings_for(tmp_path)) == tmp_path  # an absolute override wins


def test_settings_standards_section(tmp_path):
    assert Settings().standards.dir == "standards" and Settings().standards.enabled
    f = tmp_path / "factory.toml"
    f.write_text('[standards]\ndir = "other"\nenabled = false\n', encoding="utf-8")
    s = load_settings(f)
    assert s.standards.dir == "other" and not s.standards.enabled


# ------------------------------------------------------------------ detection

def test_node_repo_with_login_gets_potato_and_sunset(tmp_path):
    repo = node_login_repo(tmp_path)
    standards = load_standards(config.ROOT / "standards")
    files = git(["ls-files"], repo).splitlines()
    assert detect_applicable(standards, repo, files) == ["potato-auth", "sunset-ui"]


def test_python_repo_without_auth_markers_gets_none(tmp_path):
    repo = make_python_repo(tmp_path)
    files = git(["ls-files"], repo).splitlines()
    assert detect_applicable(load_standards(config.ROOT / "standards"), repo, files) == []


def test_problem_text_can_trigger_a_standard(tmp_path):
    repo = make_python_repo(tmp_path)
    files = git(["ls-files"], repo).splitlines()
    standards = load_standards(config.ROOT / "standards")
    assert detect_applicable(standards, repo, files, "Add a login page") == ["potato-auth"]


def test_scout_records_standards_and_baseline_violations(tmp_path):
    repo = node_login_repo(tmp_path, {"package.json": '{"dependencies": {"react": "18", "next-auth": "4"}}\n'})
    folder = make_dir(tmp_path)
    for src in ("potato-auth", "sunset-ui"):
        (folder / f"{src}.md").write_text((config.ROOT / "standards" / f"{src}.md").read_text(encoding="utf-8"),
                                          encoding="utf-8", newline="\n")
    llm = FakeLLM({"scout": ["## Overview\nx\n## Conventions\ny\n"]})
    run = RunV2.create(repo, settings_for(folder), {"scout": llm}, echo=False, run_id="S")
    info = scout(run, None, "Add login")
    assert info.standards == ["potato-auth", "sunset-ui"]
    saved = json.loads((repo / ".factory/codebase.json").read_text(encoding="utf-8"))
    assert saved["standards"] == ["potato-auth", "sunset-ui"]
    notes = (repo / ".factory/01-codebase.md").read_text(encoding="utf-8")
    assert "## Project standards" in notes and "next-auth" in notes and "already" in notes
    assert "potato.coditas.org" in notes  # required text reported (as missing)


def test_disabled_standards_detect_nothing(tmp_path):
    repo = node_login_repo(tmp_path)
    llm = FakeLLM({"scout": ["## Overview\nx\n"]})
    run = RunV2.create(repo, settings_for(tmp_path / "none", enabled=False), {"scout": llm}, echo=False, run_id="S")
    assert scout(run, None, "login").standards == []


# ------------------------------------------------------------------ the gate

def potato_run(tmp_path, repo=None):
    """A run on the node login repo with the shipped standards applicable."""
    repo = repo or node_login_repo(tmp_path)
    run, repo, reviewer = make_run(tmp_path, {"review": ["VERDICT: APPROVE"]}, repo=repo)
    info = make_info(commands={"install": "", "test": "", "lint": ""}, tests_available=False,
                     standards=["potato-auth", "sunset-ui"])
    return run, repo, info, reviewer


def test_gate_fails_when_a_task_adds_next_auth(tmp_path):
    run, repo, info, _ = potato_run(tmp_path)
    base = head(repo)
    write(repo, "package.json", '{"name": "app", "dependencies": {"react": "18", "next-auth": "^4.0.0"}}\n')
    result = run_gates(run, make_task(files_to_edit=["package.json"], no_test=True), info, base)
    assert not result.ok and not result.standards_ok
    assert "potato-auth" in result.output and "next-auth" in result.output and "package.json" in result.output
    assert "standards FAILED" in result.summary


def test_gate_fails_on_a_ui_library_and_on_violation_text(tmp_path):
    run, repo, info, _ = potato_run(tmp_path)
    base = head(repo)
    write(repo, "package.json", '{"name": "app", "dependencies": {"react": "18", "@mui/material": "5"}}\n')
    write(repo, "src/check.js", "if (bcrypt.compare(pw, hash)) ok();\n")
    result = run_gates(run, make_task(files_to_edit=["package.json", "src/check.js"], no_test=True), info, base)
    assert not result.ok
    assert "sunset-ui" in result.output and "@mui/material" in result.output
    assert "bcrypt.compare(" in result.output and "src/check.js" in result.output


def test_gate_passes_on_pre_existing_violations(tmp_path):
    repo = node_login_repo(tmp_path, {"package.json": '{"dependencies": {"react": "18", "next-auth": "4"}}\n'})
    run, repo, info, _ = potato_run(tmp_path, repo)
    base = head(repo)
    write(repo, "src/other.js", "export const other = 1;\n")
    result = run_gates(run, make_task(files_to_edit=["src/other.js"], no_test=True), info, base)
    assert result.ok and result.standards_ok


def test_gate_ignores_standards_that_do_not_apply(tmp_path):
    run, repo, info, _ = potato_run(tmp_path)
    info.standards = []
    base = head(repo)
    write(repo, "package.json", '{"dependencies": {"next-auth": "4"}}\n')
    assert run_gates(run, make_task(files_to_edit=["package.json"], no_test=True), info, base).ok


def test_find_violations_checks_manifests_for_deps_and_any_file_for_text():
    std = Standard(id="s", title="S", violation_deps=["auth0", "@clerk/"], violation_text=["evil("])
    diff = ("diff --git a/requirements.txt b/requirements.txt\n+++ b/requirements.txt\n+auth0-python==4\n"
            "-auth0-old==1\n"
            "diff --git a/notes.md b/notes.md\n+++ b/notes.md\n+we use auth0 here\n+evil(x)\n"
            "diff --git a/package.json b/package.json\n+++ b/package.json\n+    \"@clerk/nextjs\": \"1\"\n")
    found = find_violations([std], diff)
    assert [v.path for v in found] == ["requirements.txt", "notes.md", "package.json"]
    assert [v.what for v in found] == ["auth0", "evil(", "@clerk/"]


# ------------------------------------------------------------------ prompts

def test_guidance_in_coder_instructions_only_when_applicable(tmp_path):
    folder = make_dir(tmp_path, demo=DOC)
    settings = settings_for(folder)
    on = build_instructions(make_task(), make_info(standards=["demo"]), "", settings)
    off = build_instructions(make_task(), make_info(), "", settings)
    assert "Use the demo way." in on and "Project standards" in on
    assert "Use the demo way." not in off and "Project standards" not in off


def test_guidance_in_reviewer_prompt_and_system_line(tmp_path):
    folder = make_dir(tmp_path, demo=DOC)
    run, _, reviewer = make_run(tmp_path, {"review": ["VERDICT: APPROVE", "VERDICT: APPROVE"]},
                                settings=settings_for(folder))
    review_task(run, make_task(), "+x\n", make_info(standards=["demo"]))
    review_task(run, make_task(), "+x\n", make_info())
    with_std = reviewer.calls[0][1]
    assert "Treat a violation of an applicable project standard as a defect." in review2.SYSTEM
    assert "Use the demo way." in with_std and "Use the demo way." not in reviewer.calls[1][1]


def test_guidance_in_spec_and_plan_prompts(tmp_path):
    from v2.stations.plan2 import make_tasks
    from v2.stations.spec2 import make_spec
    folder = make_dir(tmp_path, demo=DOC)
    repo = make_python_repo(tmp_path)
    llm = FakeLLM({"spec": ["Goal\nAC1: x"], "plan": ['[{"id": "T01", "title": "t", "goal": "g"}]']})
    run = RunV2.create(repo, settings_for(folder), {"planner": llm}, echo=False, run_id="P")
    info = make_info(standards=["demo"])
    make_spec(run, "problem", info)
    make_tasks(run, "spec", info)
    assert all("Use the demo way." in call[1] for call in llm.calls)


# ------------------------------------------------------------------ REPORT

def test_report_lists_applicable_standards_and_required_text(tmp_path):
    repo = node_login_repo(tmp_path, {"src/auth.js": "const host = 'https://potato.coditas.org';\n"})
    run, repo, _ = make_run(tmp_path, repo=repo)
    run.save("codebase.json", json.dumps({"standards": ["potato-auth", "sunset-ui"]}))
    report = build_report(run, "DONE", "p", "", [], None, 1)
    assert "## Project standards" in report
    assert "potato-auth" in report and "potato.coditas.org" in report and "found" in report
    assert "sunset-ui" in report


def test_report_without_standards_says_none(tmp_path):
    run, _, _ = make_run(tmp_path)
    assert "none applicable" in build_report(run, "DONE", "p", "", [], None, 1)


# ------------------------------------------------------------------ run ids

def test_default_run_id_has_seconds_and_is_unique(tmp_path):
    repo = make_python_repo(tmp_path)
    first = RunV2.create(repo, Settings(), {}, echo=False)
    assert len(first.run_id.split("-")[1]) == 6  # HHMMSS
    git(["branch", first.integration_branch], repo)
    second = RunV2.create(repo, Settings(), {}, echo=False)
    assert second.run_id == f"{first.run_id}-2"
    (repo / ".factory/runs" / second.run_id).mkdir(parents=True)
    third = RunV2.create(repo, Settings(), {}, echo=False)
    assert third.run_id == f"{first.run_id}-3"


def test_explicit_run_id_is_kept(tmp_path):
    repo = make_python_repo(tmp_path)
    git(["branch", "automind/run-X"], repo)
    assert RunV2.create(repo, Settings(), {}, echo=False, run_id="X").run_id == "X"
