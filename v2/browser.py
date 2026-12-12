"""Browser check: start the target's web app, open it in a real browser (Playwright Chromium), save a screenshot.

Best effort and time-bounded: it never raises and never blocks a run for more than about two minutes.
The screenshot and the result go into `factory-logs/browser/`; the result is also logged as a decision.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from v2.commands import _kill_tree, run_cmd, safe_environ

DEV_SCRIPTS = ("dev", "start", "preview")
URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):(\d+)[^\s\x1b]*")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
START_WAIT_S = 90
SHOT_TIMEOUT_S = 90


def _dev_command(repo: Path) -> str:
    """`<pnpm|yarn|npm> run <dev|start|preview>` from the root package.json, or "" when there is none."""
    try:
        scripts = json.loads((repo / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
    except (OSError, ValueError, AttributeError):
        return ""
    name = next((s for s in DEV_SCRIPTS if s in scripts), "")
    if not name:
        return ""
    tool = "pnpm" if (repo / "pnpm-lock.yaml").exists() else "yarn" if (repo / "yarn.lock").exists() else "npm"
    return f"{tool} run {name}"


def _web_url(lines: list[str]) -> str:
    """The web app's URL from the dev server output: prefer Vite's default port, else the first URL seen."""
    urls = [m.group(0).rstrip("/.,") for line in lines for m in URL.finditer(ANSI.sub("", line))]
    return next((u for u in urls if ":5173" in u), urls[0] if urls else "")


def browser_check(run, command: str = "") -> dict:
    """Start the app, screenshot its first page, stop the app. Returns {ok, url, screenshot, note}."""
    out_dir = run.factory_dir / "browser"
    result = {"ok": False, "url": "", "screenshot": "", "note": ""}
    command = command or _dev_command(run.repo)
    if not command:
        result["note"] = "no dev/start script in package.json → browser check skipped"
        run.log.emit("decision", text=f"browser check: {result['note']}")
        return result
    proc = None
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(command, shell=True, cwd=str(run.repo), env=safe_environ(), text=True,
                                encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=(sys.platform != "win32"))
        lines: list[str] = []
        threading.Thread(target=lambda: [lines.append(line) for line in proc.stdout], daemon=True).start()
        deadline = time.time() + START_WAIT_S
        while time.time() < deadline and not _web_url(lines) and proc.poll() is None:
            time.sleep(1)
        url = _web_url(lines)
        if not url:
            result["note"] = f"`{command}` printed no local URL within {START_WAIT_S} s"
            (out_dir / "dev-server.log").write_text("".join(lines)[-20000:], encoding="utf-8")
            return result
        time.sleep(5)  # let the API and the first bundle come up
        shot = out_dir / "home.png"
        res = run_cmd(f'npx -y playwright screenshot --browser chromium --full-page --wait-for-timeout 3000 '
                      f'"{url}" "{shot}"', run.repo, SHOT_TIMEOUT_S)
        (out_dir / "dev-server.log").write_text("".join(lines)[-20000:], encoding="utf-8")
        result.update(url=url, ok=res.ok and shot.is_file(),
                      screenshot=str(shot.relative_to(run.repo)).replace("\\", "/") if shot.is_file() else "")
        result["note"] = "page opened, screenshot saved" if result["ok"] else f"screenshot failed: {res.output[-300:]}"
        return result
    except Exception as error:  # never break a run over the browser check
        result["note"] = f"browser check failed: {type(error).__name__}: {error}"
        return result
    finally:
        if proc is not None and proc.poll() is None:
            _kill_tree(proc)
        run.log.emit("decision", text=f"browser check ({result['url'] or 'no url'}): {result['note']}"[:400])
        run.log.emit("browser_check", **result)
