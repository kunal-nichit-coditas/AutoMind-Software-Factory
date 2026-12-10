"""File blocks: parse the LLM's reply into files, write them safely, freeze tests.

The LLM sends files in this format:

    === FILE: relative/path.py ===
    <file content up to the next FILE line or the end of the text>
"""
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

BLOCK_HEADER = re.compile(r"^=== FILE: (.+?) ===[ \t]*$", flags=re.M)
CACHE_DIRS = {"__pycache__", ".pytest_cache"}


def parse_file_blocks(text: str) -> dict[str, str]:
    """Return {relative_path: content}. Prose before the first block is ignored."""
    parts = BLOCK_HEADER.split(text)  # [prose, path1, content1, path2, content2, ...]
    blocks = {}
    for path, content in zip(parts[1::2], parts[2::2]):
        blocks[path.strip().replace("\\", "/")] = _clean_content(content)
    return blocks


def _clean_content(content: str) -> str:
    """Remove markdown fences the LLM likes to add; end with exactly one newline.

    - Content opens with a fence: keep only what is inside it (drop any prose after it).
    - Otherwise drop a trailing lone fence (left over when the whole reply was fenced).
    """
    lines = content.strip("\n").split("\n")
    if lines[0].startswith("```"):
        inside = lines[1:]
        closing = next((i for i, line in enumerate(inside) if line.strip() == "```"), len(inside))
        lines = inside[:closing]
    elif lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).rstrip() + "\n"


def is_test_file(rel_path: str) -> bool:
    name = PurePosixPath(rel_path.replace("\\", "/")).name
    return name.startswith("test_") and name.endswith(".py")


def safe_path(root: Path, rel_path: str) -> Path:
    """Return root / rel_path, refusing anything that could escape root."""
    windows_path = PureWindowsPath(rel_path)
    if windows_path.drive or windows_path.is_absolute() or rel_path.startswith(("/", "\\")):
        raise ValueError(f"absolute path not allowed: {rel_path}")
    if ".." in windows_path.parts:
        raise ValueError(f"'..' not allowed in path: {rel_path}")
    if not windows_path.parts:  # "", "." or "./" would mean the root folder itself
        raise ValueError(f"path names no file: {rel_path!r}")
    return root / rel_path


def write_files(root: Path, files: dict[str, str], freeze_tests: bool) -> tuple[list[str], list[str]]:
    """Write files under root. Returns (written, refused).

    With freeze_tests=True an existing test file is never overwritten.
    """
    written, refused = [], []
    for rel_path, content in files.items():
        try:
            target = safe_path(root, rel_path)
        except ValueError:
            refused.append(rel_path)
            continue
        if freeze_tests and is_test_file(rel_path) and target.exists():
            refused.append(rel_path)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")  # no CRLF on Windows
        written.append(rel_path)
    return written, refused


def _source_paths(root: Path) -> list[Path]:
    """All files under root, sorted, skipping cache folders."""
    return sorted(
        p for p in root.rglob("*")
        if p.is_file() and not CACHE_DIRS.intersection(p.relative_to(root).parts)
    )


def clear_source_files(root: Path) -> list[str]:
    """Delete every non-test file under root; return the deleted relative paths."""
    deleted = []
    for path in _source_paths(root):
        rel_path = path.relative_to(root).as_posix()
        if not is_test_file(rel_path):
            path.unlink()
            deleted.append(rel_path)
    return deleted


def read_tree(root: Path) -> str:
    """Render all text files under root (except README.md) back into file blocks."""
    chunks = []
    for path in _source_paths(root):
        rel_path = path.relative_to(root).as_posix()
        data = path.read_bytes()
        if rel_path == "README.md" or b"\0" in data:  # a NUL byte means a binary file: skip it
            continue
        text = data.decode("utf-8", errors="replace")  # never crash on a non-UTF-8 file
        if not text.endswith("\n"):
            text += "\n"  # so the next FILE header starts on its own line
        chunks.append(f"=== FILE: {rel_path} ===\n{text}")
    return "".join(chunks)
