"""The change-request inbox: `factory-logs/inbox/CR-<n>.md` files, fed by the dashboard, the CLI, dropped files or a URL."""
import json
import os
import re
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from v2.runctx2 import RunV2

CR_FILE = re.compile(r"^CR-(\d+)\.md$")
POLL_URL_EVERY_S = 30
POLL_ISSUES_EVERY_S = 60  # new GitHub issues on the repo are new stories (change requests)
POLL_URL_TIMEOUT_S = 10
URL_BODY_CHARS = 20_000
DROPPED_FILE_MIN_AGE_S = 2  # a file touched more recently may still be half written


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _next_number(inbox: Path, processed: list[str]) -> int:
    """One more than the highest CR number seen in the inbox files or the processed list."""
    numbers = [int(m.group(1)) for p in inbox.iterdir() if (m := CR_FILE.match(p.name))]
    numbers += [int(m.group(1)) for i in processed if (m := re.fullmatch(r"CR-(\d+)", str(i)))]
    return max(numbers, default=0) + 1


def _link_new(inbox: Path, text: str, first_number: int) -> str:
    """Write `text` to a temp file, then hard-link it to the first free `CR-<n>.md`; returns the id.

    The temp file means a half-written file is never seen; the link fails if the name is taken,
    so ids never collide even between processes.
    """
    temp = inbox / f".tmp-{uuid.uuid4().hex}"
    temp.write_text(text, encoding="utf-8", newline="\n")
    try:
        number = first_number
        while True:
            try:
                os.link(temp, inbox / f"CR-{number}.md")
                return f"CR-{number}"
            except FileExistsError:
                number += 1
    finally:
        temp.unlink(missing_ok=True)


def submit_to_repo(repo: Path, text: str) -> str:
    """Drop a change request into `<repo>/factory-logs/inbox/` from another process; returns its `CR-<n>` id."""
    inbox = Path(repo) / "factory-logs" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    return _link_new(inbox, text, _next_number(inbox, ChangeInbox.read_processed(inbox)))


class ChangeInbox:
    """Collects change requests; safe to call from the dashboard thread and the run thread."""

    def __init__(self, run: RunV2, poll_url: str = ""):
        self.run = run
        self.poll_url = poll_url
        self.dir = run.factory_dir / "inbox"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._announced: set[str] = set()
        self._last_url_poll = float("-inf")
        self._last_url_body = ""
        self._last_url_error = ""
        self._last_issue_poll = float("-inf")
        self._started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # only issues opened after this

    @staticmethod
    def read_processed(inbox: Path) -> list[str]:
        path = inbox / "processed.json"
        try:
            return [str(i) for i in json.loads(_read(path))]
        except (OSError, ValueError, TypeError):
            return []

    def submit(self, text: str, source: str = "dashboard") -> str:
        """Store a new change request as `CR-<n>.md` and announce it."""
        with self._lock:
            return self._store(text, source)

    def _store(self, text: str, source: str) -> str:
        cr_id = _link_new(self.dir, text, _next_number(self.dir, self.read_processed(self.dir)))
        self._announced.add(cr_id)
        self.run.log.emit("change_request_received", id=cr_id, text=text, source=source)
        return cr_id

    def poll(self) -> list[tuple[str, str]]:
        """Unprocessed (id, text) pairs, oldest first; picks up dropped files and the URL."""
        with self._lock:
            self._adopt_dropped_files()
            self._poll_url()
            self._poll_github_issues()
            done = set(self.read_processed(self.dir))
            found = []
            for path in self.dir.iterdir():
                match = CR_FILE.match(path.name)
                if match and path.stem not in done:
                    found.append((int(match.group(1)), path.stem, _read(path)))
            found.sort()
            for _, cr_id, text in found:
                if cr_id not in self._announced:  # e.g. written by `submit_to_repo` or left from a restart
                    self._announced.add(cr_id)
                    self.run.log.emit("change_request_received", id=cr_id, text=text, source="file")
            return [(cr_id, text) for _, cr_id, text in found]

    def mark_done(self, cr_id: str) -> None:
        with self._lock:
            done = self.read_processed(self.dir)
            if cr_id not in done:
                done.append(cr_id)
                temp = self.dir / f".tmp-{uuid.uuid4().hex}"
                temp.write_text(json.dumps(done), encoding="utf-8", newline="\n")
                os.replace(temp, self.dir / "processed.json")

    def _adopt_dropped_files(self) -> None:
        """Rename any other `.md`/`.txt` file in the inbox to the next `CR-<n>.md`."""
        for path in sorted(self.dir.iterdir()):
            if path.suffix.lower() in (".md", ".txt") and not CR_FILE.match(path.name):
                try:
                    too_new = time.time() - path.stat().st_mtime < DROPPED_FILE_MIN_AGE_S
                    text = _read(path).strip()
                except OSError:
                    continue
                if too_new or not text:
                    continue
                self._store(text, "file")
                path.unlink(missing_ok=True)

    def _poll_url(self) -> None:
        """GET the URL (at most every 30 s); a new non-empty body becomes a change request."""
        now = self.run.clock()
        if not self.poll_url.startswith(("http://", "https://")) or now - self._last_url_poll < POLL_URL_EVERY_S:
            return
        self._last_url_poll = now
        try:
            body = self._fetch(self.poll_url).strip()[:URL_BODY_CHARS]
        except Exception as error:  # network trouble must never stop the run
            message = str(error)
            if message != self._last_url_error:
                self._last_url_error = message
                self.run.log.emit("decision", text=f"change-request URL poll failed ({message}) → ignoring")
            return
        self._last_url_error = ""
        if body and body != self._last_url_body:
            self._last_url_body = body
            self._store(body, "url")

    def _poll_github_issues(self) -> None:
        """GitHub issues opened on the repo after the run started become change requests (once each)."""
        now = self.run.clock()
        if now - self._last_issue_poll < POLL_ISSUES_EVERY_S:
            return
        self._last_issue_poll = now
        seen_file = self.dir / "github-issues.json"
        try:
            seen = set(json.loads(seen_file.read_text(encoding="utf-8"))) if seen_file.is_file() else set()
        except ValueError:
            seen = set()
        try:
            import subprocess
            out = subprocess.run(["gh", "issue", "list", "--state", "open", "--limit", "50",
                                  "--json", "number,title,body,createdAt"], cwd=self.run.repo, capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=30, stdin=subprocess.DEVNULL)
            if out.returncode != 0:
                return  # not a GitHub repo, gh missing or not logged in: nothing to pick up
            issues = json.loads(out.stdout or "[]")
        except Exception:
            return  # never stop the run over this
        for issue in sorted(issues, key=lambda i: i.get("number", 0)):
            number = issue.get("number")
            if number in seen or str(issue.get("createdAt", "")) < self._started_at:
                continue
            seen.add(number)
            text = f"GitHub issue #{number}: {issue.get('title', '').strip()}\n\n{(issue.get('body') or '').strip()}"
            self._store(text[:URL_BODY_CHARS], "github")
        seen_file.write_text(json.dumps(sorted(seen)), encoding="utf-8", newline="\n")

    @staticmethod
    def _fetch(url: str) -> str:
        with urllib.request.urlopen(url, timeout=POLL_URL_TIMEOUT_S) as response:
            if not response.geturl().startswith(("http://", "https://")):  # a redirect to file:// etc.
                raise ValueError("redirected to a non-http(s) URL")
            return response.read(URL_BODY_CHARS * 4).decode("utf-8", errors="replace")
