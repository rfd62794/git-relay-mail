"""A reader's cursor on disk: atomic writes, with the previous value kept as a backup.

States reported by `load`:
- "ok": the cursor file was read.
- "fresh": neither the file nor its backup exists (a new reader).
- "recovered": the file was missing or corrupt, and its `.bak` was used.
- "corrupt": the file is corrupt and there is no usable backup; reading starts over.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .core import Cursor, MailError


def _bak(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def _read(path: Path) -> Cursor | None:
    try:
        return Cursor.from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, MailError):
        return None


def load(path: str | Path) -> tuple[Cursor, str]:
    path = Path(path)
    cur = _read(path)
    if cur is not None:
        return cur, "ok"
    bak = _read(_bak(path))
    if bak is not None:
        return bak, "recovered"
    if not path.exists() and not _bak(path).exists():
        return Cursor(), "fresh"
    return Cursor(), "corrupt"


def save(path: str | Path, cursor: Cursor) -> None:
    """Write to a temp file, fsync, keep the old file as `.bak`, then rename into place.
    A crash at any point leaves either the new file or a readable backup."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cursor.to_json(), fh)
            fh.flush()
            os.fsync(fh.fileno())
        if _read(path) is not None:
            os.replace(path, _bak(path))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
