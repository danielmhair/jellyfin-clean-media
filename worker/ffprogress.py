"""Run an ffmpeg command that reads a whole film, reporting how far it has got.

Subtitle extraction, audio extraction and renders all read the entire file —
the streams are interleaved through it — and over a slow network share that
is many minutes. Without this they sat on one stage message the whole time,
indistinguishable from a hang.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Optional

Progress = Optional[Callable[[Optional[float], str], None]]


def media_seconds(media: Path) -> float:
    """Container duration in seconds (one quick ffprobe), or 0 if unknown."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(media)],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        return float(out or 0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


def run_ffmpeg(
    cmd: list[str],
    media: Path,
    progress: Progress,
    label: str,
    lo: float = 0.0,
    hi: float = 1.0,
    duration_s: Optional[float] = None,
    offset_s: float = 0.0,
) -> tuple[int, str]:
    """Run ``cmd`` (starting with "ffmpeg"), mapping its position in the film
    onto the job's progress between ``lo`` and ``hi``. Returns (returncode,
    stderr). The process is killed if the caller's progress raises (a cancel
    or pause), so a stopped job never leaves ffmpeg reading on.
    """
    assert cmd and Path(cmd[0]).stem.lower() == "ffmpeg", cmd
    total = duration_s if duration_s is not None else media_seconds(media)
    try:
        gb = media.stat().st_size / 1024**3
    except OSError:
        gb = 0.0
    full = [cmd[0], "-nostdin", "-progress", "pipe:1", *cmd[1:]]
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as err:
        proc = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=err,
                                text=True, errors="replace")
        assert proc.stdout is not None
        try:
            last = -1.0
            for line in proc.stdout:
                if not progress or not total or not line.startswith("out_time_ms="):
                    continue
                try:
                    secs = offset_s + int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                frac = max(0.0, min(secs / total, 1.0))
                if frac - last >= 0.01:
                    last = frac
                    progress(
                        lo + (hi - lo) * frac,
                        f"{label}: {frac * 100:.0f}%" + (f" of {gb:.1f} GB" if gb else ""),
                    )
            proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        err.seek(0)
        return proc.returncode, err.read()
