"""A film's parents'-guide notes: what the administrator already knows is in it.

Pasted by hand from a parents' guide (IMDb, Kids-In-Mind, Common Sense, ...)
and stored beside the film as ``<name>.cleanmedia-guide.txt``. Fetching those
sites automatically isn't allowed by their terms, so the app links out to
them and keeps whatever the administrator pastes.

The Claude passes read it as *background about the whole film* — never as a
claim about any one frame — so a known scene is easier to recognise without
every dim bedroom being read as one.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

#: Long enough for any real guide; bounded so a stray paste can't bloat
#: every request (the text rides along with each frame, cached).
MAX_CHARS = 6000


def guide_path(media: Path) -> Path:
    return media.with_name(media.stem + ".cleanmedia-guide.txt")


def load_guide(media: Path) -> str:
    path = guide_path(media)
    try:
        return path.read_text(encoding="utf-8").strip()[:MAX_CHARS]
    except (FileNotFoundError, OSError):
        return ""


def save_guide(media: Path, text: str) -> str:
    """Store (or, with empty text, remove) the guide. Atomic write."""
    text = (text or "").strip()[:MAX_CHARS]
    path = guide_path(media)
    if not text:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return ""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    return text
