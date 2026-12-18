"""Small, dependency-free helpers for local settings and diagnostic reports."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from typing import Iterator


def atomic_write_text(path: str, text: str) -> None:
    """Publish only a complete UTF-8 file, even on a failed write or replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp",
        mode="w", encoding="utf-8", delete=False,
    )
    try:
        with temp:
            temp.write(text)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, target)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def reverse_lines(path: str, block_size: int = 16384) -> Iterator[str]:
    """Read the newest lines first without loading an entire log into memory."""
    with open(path, "rb") as stream:
        pos = stream.seek(0, os.SEEK_END)
        partial = b""
        while pos:
            size = min(pos, block_size)
            pos -= size
            stream.seek(pos)
            lines = (stream.read(size) + partial).split(b"\n")
            partial = lines[0]
            for line in reversed(lines[1:]):
                if line.strip():
                    yield line.decode("utf-8", errors="replace").rstrip("\r")
        if partial.strip():
            yield partial.decode("utf-8", errors="replace").rstrip("\r")
