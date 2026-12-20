"""Shot detection with correct frame-rate handling.

Container frame rate lies on telecined DVD sources: an NTSC MPEG-2 rip
advertises 29.97fps while the decoder emits 23.976 progressive frames per
second. Converting frame numbers to timestamps with the advertised rate
puts every shot boundary at 0.8x its real time — silently, and the error
grows across the film. Always measure the rate the decoder actually
produces.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .retry import retry_media_read


class TransientMediaRead(RuntimeError):
    """A media read that failed but is likely to succeed on retry.

    Raised when a decode comes up short — the usual symptom of a NAS/SMB read
    that was dropped mid-stream rather than a genuinely broken file. Retried by
    ``retry_media_read``; if every attempt fails, the last one surfaces unchanged.
    """


class PartialTimeline(TransientMediaRead):
    """Shot detection covered far less of the film than its true duration.

    Almost always a decode that stopped short (a dropped share read), so it is
    retried; a truly truncated file fails every attempt and this is raised.
    """


@dataclass
class Shot:
    index: int
    start_frame: int
    end_frame: int
    start_s: float
    end_s: float

    @property
    def duration_s(self) -> float:
        return self.end_s - self.start_s


def media_duration(media_path: Path) -> float:
    """Wall-clock duration in seconds, straight from the container.

    Cheap (a single ffprobe, no decode) and reliable even on telecined
    sources: only the *frame rate* lies there, not the duration. Use this
    when a render needs the film's length to compute skip keeps but does not
    need the full decode-and-count that true_fps does.
    """
    def run() -> float:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "csv=p=0", str(media_path),
            ],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        return float(out)  # empty output (a dropped read) raises ValueError → retried

    # A flaky share makes ffprobe exit non-zero or return nothing; retry before
    # failing the job. See worker/retry.py.
    return retry_media_read(
        run, transient=(subprocess.CalledProcessError, ValueError)
    )


def true_fps(media_path: Path) -> tuple[float, float, int]:
    """Return (fps, duration_s, frame_count) as the decoder actually emits them."""
    duration = media_duration(media_path)

    # Decode-and-discard is the only reliable count: nb_frames is often absent
    # or wrong, and container fps cannot be trusted on telecined sources.
    def run() -> int:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-nostats", "-i", str(media_path),
                "-map", "0:v:0", "-f", "null", "-",
            ],
            capture_output=True, text=True, errors="replace",
        )
        frames = 0
        for token in proc.stderr.split():
            if token.startswith("frame="):
                frames = int(token.split("=", 1)[1] or 0)
        for line in reversed(proc.stderr.splitlines()):
            if "frame=" in line:
                part = line.split("frame=", 1)[1].strip().split()[0]
                if part.isdigit():
                    frames = int(part)
                break
        if not frames:
            # A decode that emitted no frames is a dropped share read far more
            # often than a truly empty file — retry it (see worker/retry.py).
            raise TransientMediaRead(f"could not measure frame count for {media_path}")
        return frames

    frames = retry_media_read(run, transient=(TransientMediaRead,))
    if duration <= 0:
        raise RuntimeError(f"could not measure duration for {media_path}")
    return frames / duration, duration, frames


def media_timing(media_path: Path) -> tuple[float, float, int]:
    """(fps, duration_s, approximate frame count) from the container, quickly.

    Shot detection needs only the true *duration* (it rescales its own
    timeline onto it); the frame count is just a placeholder for the
    one-shot fallback. :func:`true_fps` gets an exact count by decoding the
    whole film — a second full read that, over a slow network share, cost as
    long as the detection itself.
    """
    duration = media_duration(media_path)
    fps = 0.0
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate,r_frame_rate", "-of", "json", str(media_path)],
            capture_output=True, text=True, timeout=60,
        ).stdout
        stream = (json.loads(out or "{}").get("streams") or [{}])[0]
        for key in ("avg_frame_rate", "r_frame_rate"):
            num, _, den = str(stream.get(key) or "0/0").partition("/")
            if float(den or 0):
                fps = float(num) / float(den)
                break
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    fps = fps or 24.0
    if duration <= 0:
        raise RuntimeError(f"could not measure duration for {media_path}")
    return fps, duration, int(duration * fps)


#: A feature film's shots average a few seconds. A list averaging longer than
#: this found (almost) no cuts — detection failed, e.g. on a very dark film.
MAX_PLAUSIBLE_AVG_SHOT_S = 60.0
#: Length of the stand-in "shots" used when no real cuts could be found, so
#: findings stay pinned to short moments instead of one whole-film "scene".
FALLBACK_WINDOW_S = 6.0


def shots_look_wrong(shots: list[Shot]) -> bool:
    """True for a shot list that can't be a real film's cut list."""
    if not shots:
        return True
    span = max(s.end_s for s in shots) - min(s.start_s for s in shots)
    return span > 600 and span / len(shots) > MAX_PLAUSIBLE_AVG_SHOT_S


def time_windows(duration_s: float, window_s: float = FALLBACK_WINDOW_S, fps: float = 24.0) -> list[Shot]:
    """Fixed-length stand-in shots covering the whole film."""
    shots, t, i = [], 0.0, 0
    while t < duration_s:
        end = min(duration_s, t + window_s)
        shots.append(Shot(i, int(t * fps), int(end * fps), t, end))
        t, i = end, i + 1
    return shots


# Reaching the true duration by scaling scenedetect's timeline up by more than
# this is not a frame-rate mislabel (telecine pulldown tops out at 29.97/23.976
# ≈ 1.25×) but a decode that stopped well short of the film — a genuinely
# partial timeline we refuse rather than smear across the whole runtime.
_MAX_TIMELINE_STRETCH = 1.5


def detect_shots(
    media_path: Path,
    threshold: float = 27.0,
    progress: Optional[Callable[[float, str], None]] = None,
) -> list[Shot]:
    """Detect shot boundaries, timed against the film's true duration.

    PySceneDetect times shots in the container's frame space. On a telecined
    MPEG-2 DVD rip that space runs at the advertised rate (29.97) while the film
    really plays at the decoded rate, so its timecodes come up short of the true
    runtime — by enough (5–20%) to look like a truncated analysis and, before,
    to fail the film outright. But the shot *positions* are right; only the
    seconds-per-frame is wrong, and uniformly so. So rescale scenedetect's whole
    timeline onto the reliable container duration: the last shot maps to the end,
    every shot lands proportionally, and no boundary can fall past EOF. A
    constant frame-rate lie is corrected exactly by a constant factor. A decode
    that genuinely stopped short would need too large a factor and is refused
    (see ``_MAX_TIMELINE_STRETCH``) rather than stretched over the whole film —
    so we neither drop the tail of a telecined rip nor analyze a partial one.
    """
    from scenedetect import ContentDetector, SceneManager, open_video
    from scenedetect.video_stream import VideoOpenFailure

    fps, duration, frames = media_timing(media_path)

    # One full detection pass. A partial decode (a dropped share read) trips the
    # coverage guard below as PartialTimeline, which retry_media_read re-runs —
    # so a flaky read gets another decode rather than failing the whole film.
    # VideoOpenFailure at the open() call itself is the same class of flaky-NAS
    # symptom (see worker/retry.py) — a dropped SMB session mid-open, not a
    # corrupt file — so it gets the same retry rather than failing the job
    # outright on one bad moment.
    def one_pass() -> list[Shot]:
        video = open_video(str(media_path))
        manager = SceneManager()
        manager.add_detector(ContentDetector(threshold=threshold))
        if progress is None:
            manager.detect_scenes(video, show_progress=False)
        else:
            # Called at every cut found — frequent enough to show the decode
            # moving through the film (a slow share read looked frozen).
            last = [-1.0]

            def on_cut(_frame, timecode) -> None:
                try:
                    frac = min(timecode.get_seconds() / duration, 1.0)
                except Exception:  # noqa: BLE001 — progress is best-effort
                    return
                if frac - last[0] >= 0.01:
                    last[0] = frac
                    progress(frac, f"finding scene cuts: {frac * 100:.0f}% through the film")

            manager.detect_scenes(video, show_progress=False, callback=on_cut)
        scenes = manager.get_scene_list()
        if not scenes:
            return [Shot(0, 0, frames, 0.0, duration)]

        # How far scenedetect thinks the film runs, in its own (frame-rate-lying)
        # timeline. Rescale that onto the true duration so full coverage is exact.
        span = scenes[-1][1].get_seconds()
        if span <= 0:
            raise TransientMediaRead(
                f"shot detection produced an empty timeline for {media_path}"
            )
        scale = duration / span
        if scale > _MAX_TIMELINE_STRETCH:
            raise PartialTimeline(
                f"shot detection covered only {span:.0f}s of a {duration:.0f}s "
                f"film ({span / duration:.0%}) — decode stopped short, refusing a "
                "partial timeline"
            )

        shots: list[Shot] = []
        for i, (start, end) in enumerate(scenes):
            start_s = min(duration, start.get_seconds() * scale)
            end_s = min(duration, end.get_seconds() * scale)
            if start_s >= duration:
                break
            shots.append(Shot(i, start.get_frames(), end.get_frames(), start_s, end_s))
        if not shots:
            return [Shot(0, 0, frames, 0.0, duration)]
        return shots

    return retry_media_read(one_pass, transient=(TransientMediaRead, VideoOpenFailure))


def sample_times(
    shot: Shot, max_gap_s: float = 2.5, min_samples: int = 1
) -> list[float]:
    """Timestamps to inspect within a shot.

    One frame per shot is enough for a static shot, but a long take can pan,
    reveal a new character, or change what is on screen entirely — so longer
    shots get proportionally more samples, capped by max_gap_s. Sampling is
    inset from the boundaries to avoid dissolves and motion blur on the cut.

    min_samples guards the other failure mode: a single frame of a short
    shot can catch an unlucky moment (an actor mid-turn, a dark beat) and
    miss content that is plainly visible a second later.
    """
    span = shot.duration_s
    if span <= 0:
        return [shot.start_s]
    n = max(1, int(span // max_gap_s) + (1 if span > max_gap_s else 0))
    n = max(n, min_samples)
    if n == 1:
        return [shot.start_s + span / 2]
    inset = min(0.25, span / 10)
    usable = span - 2 * inset
    return [shot.start_s + inset + usable * i / (n - 1) for i in range(n)]


def load_shots(path: Path) -> list[Shot]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Shot(**s) for s in data]


def save_shots(shots: list[Shot], path: Path) -> None:
    # Temp file + replace: a truncated shot cache would fail every future
    # visual pass on this film (it's loaded before anything else runs).
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps([s.__dict__ for s in shots], indent=1), encoding="utf-8")
    os.replace(tmp, path)
