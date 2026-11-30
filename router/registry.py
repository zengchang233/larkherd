"""sessions_registry.txt: one session per line, `name | dir or repo | doing | updated`.

A session gets a group only if its herdr workspace is allowlisted AND it is registered here. The name may
be written as `workspace_id/name` to disambiguate equal names in different workspaces.
"""
import os
import tempfile
import time
from pathlib import Path
from typing import List, Optional

from common import HERE, file_lock

PATH = HERE / "sessions_registry.txt"


def load(path: Path = None) -> List[dict]:
    path = path or PATH
    rows = []
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cells = [c.strip() for c in line.split("|")]
        if not cells[0]:
            continue
        cells += [""] * (4 - len(cells))
        rows.append({"name": cells[0], "dir": cells[1], "doing": cells[2], "updated": cells[3]})
    return rows


def find(name: str, workspace_id: str = "", path: Path = None) -> Optional[dict]:
    rows = load(path)
    for row in rows:
        if workspace_id and row["name"] == f"{workspace_id}/{name}":
            return row
    for row in rows:
        if row["name"] == name:
            return row
    return None


def _atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    if path.is_symlink():
        raise PermissionError(f"unsafe_registry_symlink:{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def upsert(name: str, directory: str = "", doing: str = "", path: Path = None) -> None:
    path = Path(path or PATH)
    stamp = time.strftime("%m-%d %H:%M")
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        out, done = [], False
        for line in lines:
            cells = [c.strip() for c in line.split("|")]
            if not done and cells and cells[0] == name and not line.lstrip().startswith("#"):
                cells += [""] * (4 - len(cells))
                out.append(" | ".join([name, directory or cells[1], doing or cells[2], stamp]))
                done = True
            else:
                out.append(line)
        if not done:
            out.append(" | ".join([name, directory, doing, stamp]))
        _atomic_write_text(path, "\n".join(out) + "\n")


EXIT_NOTES = ("已退出，群已解散", "已退出（群未能解散）")


def task_of(doing: str) -> str:
    """The task a registry line describes, without the note the bridge adds when the session exits."""
    text = str(doing or "").strip()
    changed = True
    while changed:
        changed = False
        for note in EXIT_NOTES:
            if text == note:
                return ""
            if text.endswith(f"（{note}）"):
                text, changed = text[:-len(note) - 2].rstrip(), True
    return text


def exit_doing(doing: str, dissolved: bool) -> str:
    """The line's new `doing` once the session exited: its task kept, the exit noted after it."""
    note = EXIT_NOTES[0] if dissolved else EXIT_NOTES[1]
    task = task_of(doing)
    return f"{task}（{note}）" if task else note
