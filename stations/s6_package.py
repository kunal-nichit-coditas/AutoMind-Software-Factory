"""Station 6: write the app's README and zip the app."""
import zipfile
from pathlib import Path

import files
from runctx import Run

SYSTEM = """You write the README.md for a small Python program.
Cover: what it is, how to run it (python main.py), how to test it (python -m pytest).
Be short and accurate to the code you are shown. Reply with the README text only."""


def _strip_fence(text: str) -> str:
    lines = text.strip().split("\n")
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
        lines = lines[1:-1]
    return "\n".join(lines).strip() + "\n"


def package(run: Run, spec: str) -> Path:
    """Write app/README.md, zip app/ into dist/<slug>.zip, return the zip path."""
    run.log.emit("station_started", station="package", attempt=1)
    reply = run.call_llm("package", SYSTEM, f"Spec:\n{spec}\n\nCode:\n{files.read_tree(run.app_dir)}\n")
    readme = run.app_dir / "README.md"
    readme.write_text(_strip_fence(reply), encoding="utf-8", newline="\n")

    slug = run.run_dir.name.split("-", 2)[2]  # folder is <YYYYMMDD>-<HHMMSS>-<slug>
    dist = run.run_dir / "dist"
    dist.mkdir(exist_ok=True)
    zip_path = dist / f"{slug}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(run.app_dir.rglob("*")):
            if path.is_file() and not (set(path.relative_to(run.app_dir).parts) & files.CACHE_DIRS):
                zf.write(path, path.relative_to(run.app_dir).as_posix())

    run.log.emit("files_written", station="package", written=[run.rel(readme), run.rel(zip_path)], refused=[])
    run.log.emit("station_finished", station="package", status="passed")
    return zip_path
