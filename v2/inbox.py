"""The change-request inbox: `.factory/inbox/CR-<n>.md` files, fed by the dashboard, the CLI, dropped files or a URL."""
import json
import os
import re
import threading
import urllib.request
import uuid
from pathlib import Path

from v2.runctx2 import RunV2

CR_FILE = re.compile(r"^CR-(\d+)\.md$")
POLL_URL_EVERY_S = 30
POLL_URL_TIMEOUT_S = 10


def _next_number(inbox: Path, processed: list[str]) -> int:
    """One more than the highest CR number seen in the inbox files or the processed list."""
    numbers = [int(m.group(1)) for p in inbox.iterdir() if (m := CR_FILE.match(p.name))]
    numbers += [int(i[3:]) for i in processed if re.fullmatch(r"CR-\d+", i)]
    return max(numbers, default=0) + 1


def submit_to_repo(repo: Path, text: str) -> str:
    """Drop a change request into `<repo>/.factory/inbox/` from another process; returns its `CR-<n>` id.

    The text is written to a temp file first and then hard-linked to the final name, which
    fails if the name is taken, so a half-written file is never seen and ids never collide.
    """
    inbox = Path(repo) / ".factory" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    temp = inbox / f".tmp-{uuid.uuid4().hex}"
    temp.write_text(text, encoding="utf-8", newline="\n")
    try:
        processed = ChangeInbox.read_processed(inbox)
        number = _next_number(inbox, processed)
        while True:
            try:
                os.link(temp, inbox / f"CR-{number}.md")
                return f"CR-{number}"
            except FileExistsError:
                number += 1
    finally:
        temp.unlink(missing_ok=True)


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

    @staticmethod
    def read_processed(inbox: Path) -> list[str]:
        path = inbox / "processed.json"
        try:
            return list(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return []

    def submit(self, text: str, source: str = "dashboard") -> str:
        """Store a new change request as `CR-<n>.md` and announce it."""
        with self._lock:
            return self._store(text, source)

    def _store(self, text: str, source: str) -> str:
        number = _next_number(self.dir, self.read_processed(self.dir))
        cr_id = f"CR-{number}"
        (self.dir / f"{cr_id}.md").write_text(text, encoding="utf-8", newline="\n")
        self._announced.add(cr_id)
        self.run.log.emit("change_request_received", id=cr_id, text=text, source=source)
        return cr_id

    def poll(self) -> list[tuple[str, str]]:
        """Unprocessed (id, text) pairs, oldest first; picks up dropped files and the URL."""
        with self._lock:
            self._adopt_dropped_files()
            self._poll_url()
            done = set(self.read_processed(self.dir))
            found = []
            for path in self.dir.iterdir():
                match = CR_FILE.match(path.name)
                if match and path.stem not in done:
                    found.append((int(match.group(1)), path.stem, path.read_text(encoding="utf-8")))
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
                (self.dir / "processed.json").write_text(json.dumps(done), encoding="utf-8", newline="\n")

    def _adopt_dropped_files(self) -> None:
        """Rename any other `.md`/`.txt` file in the inbox to the next `CR-<n>.md`."""
        for path in sorted(self.dir.iterdir()):
            if path.suffix.lower() in (".md", ".txt") and not CR_FILE.match(path.name):
                text = path.read_text(encoding="utf-8")
                self._store(text, "file")
                path.unlink()

    def _poll_url(self) -> None:
        """GET the URL (at most every 30 s); a new non-empty body becomes a change request."""
        now = self.run.clock()
        if not self.poll_url or now - self._last_url_poll < POLL_URL_EVERY_S:
            return
        self._last_url_poll = now
        try:
            body = self._fetch(self.poll_url).strip()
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

    @staticmethod
    def _fetch(url: str) -> str:
        with urllib.request.urlopen(url, timeout=POLL_URL_TIMEOUT_S) as response:
            return response.read().decode("utf-8", errors="replace")
