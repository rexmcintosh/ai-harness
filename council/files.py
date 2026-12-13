"""Local text files accepted by Council's directory commands."""
from __future__ import annotations

import stat
from collections.abc import Iterator
from pathlib import Path


def text_files(root: Path) -> Iterator[Path]:
    """Yield visible, readable text files in the same order as sorted(root.rglob("*"))."""
    if any(part.startswith(".") for part in root.parts):
        return

    pending = [root]
    while pending:
        path = pending.pop()
        try:
            # As with rglob, an explicit directory is the starting point. Never
            # follow links found inside it or accept a symlink as a single file.
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode) or (path == root and path.is_dir()):
                # Reverse for the stack so each subtree precedes its next sibling.
                children = (child for child in path.iterdir() if not child.name.startswith("."))
                pending.extend(sorted(children, reverse=True))
                continue
            if not stat.S_ISREG(mode):
                continue
            with path.open("rb") as stream:
                binary = b"\x00" in stream.read(4096)
        except OSError:
            continue
        if not binary:
            yield path
