"""The code engine: the step that edits files. Aider is the default; the interface keeps it swappable."""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from files import safe_path
from v2.commands import run_args, safe_environ
from v2.repo import git
from v2.runctx2 import RunV2
from v2.settings import Settings
from v2.tasks import Task
from v2.usage_proxy import UsageProxy

NOT_INSTALLED = "aider not installed: run uv tool install --python 3.12 aider-chat"
REPO_MAP_TIMEOUT_S = 120
AIDER_RUN_MARGIN_S = 120  # an Aider run may take one full request plus this
CODEBASE_NOTES = "factory-logs/01-codebase.md"
# UI libraries may ship rules for coding agents inside their package (e.g. <pkg>/agents/llms.txt).
PACKAGE_GLOBS = ("node_modules/@*/*", "node_modules/*", "*/node_modules/@*/*", "*/*/node_modules/@*/*")
AGENT_RULE_NAMES = ("llms.txt", "agents/llms.txt", "agents/rules.md")  # read by the coder when a package ships them


def agent_rule_files(repo: Path | None) -> list[str]:
    """Relative paths of agent-rule files shipped inside installed packages that have an `agents/` folder
    (`llms.txt` at the package root or in `agents/`, plus `agents/rules.md`); deduplicated by package."""
    if repo is None:
        return []
    found: dict[str, list[str]] = {}
    for pattern in PACKAGE_GLOBS:
        try:
            for package_dir in Path(repo).glob(pattern):
                package = "/".join(package_dir.parts[-2:]) if package_dir.parts[-2].startswith("@") \
                    else package_dir.name
                if package in found or not (package_dir / "agents").is_dir():
                    continue
                files = [(package_dir / name).relative_to(repo).as_posix() for name in AGENT_RULE_NAMES
                         if (package_dir / name).is_file()]
                if files:
                    found[package] = files
        except OSError:
            continue
    return sorted(f for files in found.values() for f in files)


@dataclass
class EditResult:
    ok: bool
    changed_files: list[str]
    log: str
    seconds: float


class CodeEngine(Protocol):
    def edit(self, run: RunV2, task: Task, instructions: str) -> EditResult: ...

    def repo_map(self, run: RunV2) -> str: ...


def changed_files(repo: Path) -> list[str]:
    """Paths changed or created in the working tree (untracked included), without `factory-logs/` and `.aider*`."""
    out = git(["-c", "core.quotepath=false", "status", "--porcelain", "-uall"], repo)
    paths = []
    for line in out.splitlines():
        path = re.sub(r"^\s*\S{1,2}\s+", "", line)  # drop the status code (git() strips the first line)
        if " -> " in path:  # rename: keep the new name
            path = path.split(" -> ")[-1]
        path = path.strip('"')
        if path and not path.startswith("factory-logs/") and not any(part.startswith(".aider") for part in Path(path).parts):
            paths.append(path)
    return paths


MODEL_SETTINGS_FILE = "model-settings.yml"  # in factory-logs/aider/; Aider model settings (reasoning_tag)


class AiderEngine:
    """Runs `aider` once per attempt, pointed at our usage proxy, never holding a real key."""

    def __init__(self, settings: Settings, proxy: UsageProxy):
        self.settings = settings
        self.proxy = proxy
        self._attempts: dict[str, int] = {}

    # ------------------------------------------------------------ building blocks

    def _base_flags(self, aider_dir: Path) -> list[str]:
        """Flags shared by edit and repo-map runs. History files live in `factory-logs/aider/`, not the repo."""
        coder = self.settings.role("coder")
        return ["--model", f"openai/{coder.model}", "--no-pretty", "--no-check-update",
                "--analytics-disable", "--no-show-model-warnings", "--no-gitignore",
                "--no-detect-urls", "--no-suggest-shell-commands",
                "--map-tokens", "1024", "--yes-always",
                "--input-history-file", str(aider_dir / "input.history"),
                "--chat-history-file", str(aider_dir / "chat.history.md"),
                "--llm-history-file", str(aider_dir / "llm.history"),
                "--no-restore-chat-history",
                "--env-file", str(aider_dir / "proxy.env"),
                *(["--model-settings-file", str(aider_dir / MODEL_SETTINGS_FILE)] if coder.reasoning_tag else [])]

    def _write_proxy_env(self, run: RunV2) -> None:
        """Aider loads .env files from home, repo and cwd (override=True) and then --env-file last,
        so this file pins the endpoint to our proxy even if the target repo ships its own .env."""
        run.save("aider/proxy.env", f"OPENAI_API_BASE={self.proxy.url_for('coder')}\nOPENAI_API_KEY=via-proxy\n")
        coder = self.settings.role("coder")
        if coder.reasoning_tag:  # tell Aider to strip inline reasoning (`<thought>...`) before parsing edits
            run.save(f"aider/{MODEL_SETTINGS_FILE}",
                     f"- name: openai/{coder.model}\n  reasoning_tag: {coder.reasoning_tag}\n")

    @staticmethod
    def _exclude_aider_files(repo: Path) -> None:
        """Keep Aider's own files (tags cache etc.) out of `git add -A`; written once."""
        exclude = Path(git(["rev-parse", "--git-path", "info/exclude"], repo))
        exclude = exclude if exclude.is_absolute() else repo / exclude
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if ".aider*" not in text.splitlines():
            exclude.parent.mkdir(parents=True, exist_ok=True)
            exclude.write_text(text + ("" if not text or text.endswith("\n") else "\n") + ".aider*\n",
                               encoding="utf-8", newline="\n")

    def aider_command(self, task: Task, message_file: Path, repo: Path | None = None) -> list[str]:
        """The full argv; starts with a bare `aider` that `edit` replaces by the resolved path."""
        coder = self.settings.role("coder")
        cmd = ["aider", *self._base_flags(Path(message_file).parent), "--edit-format", coder.edit_format,
               "--no-stream", "--timeout", str(self.request_timeout_s()), "--no-auto-commits",
               "--message-file", str(message_file)]
        for path in task.files_to_edit:
            cmd += ["--file", path]
        for path in task.files_to_read:
            cmd += ["--read", path]
        if repo is None or (repo / CODEBASE_NOTES).exists():  # skip the notes if Scout never wrote them
            cmd += ["--read", CODEBASE_NOTES]
        for path in agent_rule_files(repo):  # e.g. the UI library's rules: follow them for every screen
            cmd += ["--read", path]
        return cmd

    def request_timeout_s(self) -> int:
        """Aider's per-request timeout: long enough for the proxy to try every provider in the coder's chain."""
        return int(self.proxy.client_timeout("coder"))

    def run_timeout_s(self) -> int:
        """The whole Aider run: `aider_s`, but never shorter than one request plus two minutes."""
        return max(self.settings.timeouts.aider_s, self.request_timeout_s() + AIDER_RUN_MARGIN_S)

    def aider_env(self) -> dict[str, str]:
        """Our environment minus anything secret-looking, plus the proxy endpoint and a dummy key."""
        env = safe_environ()
        env["OPENAI_API_BASE"] = self.proxy.url_for("coder")
        env["OPENAI_API_KEY"] = "via-proxy"
        env["AIDER_ANALYTICS"] = "false"
        return env

    # ------------------------------------------------------------------ interface

    def edit(self, run: RunV2, task: Task, instructions: str) -> EditResult:
        exe = shutil.which("aider")
        if not exe:
            run.log.emit("decision", text=NOT_INSTALLED)
            return EditResult(False, [], NOT_INSTALLED, 0.0)
        attempt = self._attempts[task.id] = self._attempts.get(task.id, 0) + 1
        self._exclude_aider_files(run.repo)
        self._write_proxy_env(run)
        created = []  # files we pre-create because Aider only edits files that exist
        for path in task.files_to_edit:
            try:
                target = safe_path(run.repo, path)
            except ValueError as exc:
                run.log.emit("decision", text=f"skipping file outside the repo for {task.id}: {exc}")
                continue
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
                created.append(target)
        message_rel = run.save(f"aider/{task.id}-{attempt}-message.md", instructions)
        message_file = run.factory_dir / message_rel
        cmd = self.aider_command(task, message_file, run.repo)
        cmd[0] = exe
        result = run_args(cmd, run.repo, self.run_timeout_s(), self.aider_env())
        log = result.output + ("\n[timed out]" if result.timed_out else "")
        run.save(f"aider/{task.id}-{attempt}.log", log)
        if not result.ok:  # drop placeholders Aider never filled
            for target in created:
                if target.exists() and target.stat().st_size == 0:
                    target.unlink()
        files = changed_files(run.repo)
        return EditResult(result.ok, files, log, result.seconds)

    def repo_map(self, run: RunV2) -> str:
        exe = shutil.which("aider")
        if not exe:
            raise RuntimeError(NOT_INSTALLED)
        self._write_proxy_env(run)
        cmd = [exe, *self._base_flags(run.factory_dir / "aider"), "--show-repo-map"]
        result = run_args(cmd, run.repo, REPO_MAP_TIMEOUT_S, self.aider_env())
        if not result.ok:
            raise RuntimeError(f"aider --show-repo-map failed: {result.output[-500:]}")
        return result.output


