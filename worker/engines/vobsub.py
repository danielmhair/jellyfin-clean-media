"""OCR for image-based DVD subtitles (VobSub).

Most DVD rips carry only `dvd_subtitle` streams — bitmaps, not text — so
the subtitle engine cannot read them even though a human already
transcribed every line. OCR recovers that text, which measurably beats ASR
on the same dialogue.

Two details make the difference between garbage and near-perfect output:

* Track choice. A disc typically carries several English subtitle streams
  and most of them are *forced* tracks holding only on-screen signage.
  One disc tested here has three: two with 12 packets and one with 1333.
  Picking by language alone lands on a forced track and silently yields
  nothing. Picking the *fullest* track is just as wrong: commentary and
  pop-up trivia tracks are also tagged English and hold more entries than
  the dialogue (1095 dialogue vs 12570 trivia on one disc). Discs put the
  dialogue first, so the first substantial track wins.

* Compositing. DVD subtitles are white glyphs with a black outline over a
  transparent background. Flattening onto white leaves hollow outlines that
  OCR reads as noise ("SUPEMHIMMUNS SyStEMs"). Flattening onto black and
  then inverting gives clean black-on-white ("super-immune systems...").
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Optional

from .subtitles import Cue, check_read_complete, is_commentary_track

IMAGE_SUB_CODECS = {"dvd_subtitle", "dvdsub", "hdmv_pgs_subtitle", "pgssub"}
# Tesseract is materially more accurate on larger glyphs; DVD subs are 720x480.
OCR_SCALE = 3
MIN_CUE_MS = 300
MAX_CUE_MS = 7000
# Below this many packets a track is signage/forced, not dialogue.
FORCED_TRACK_MAX_PACKETS = 50
# A feature's dialogue runs to ~900+ entries, but a forced track can reach a
# couple of hundred (foreign-language scenes). Tracks at or above this are
# preferred; smaller ones are used only when nothing bigger exists.
DIALOGUE_MIN_PACKETS = 300
# A real subtitle bitmap is 1-5 KB. A track averaging less than this is blank
# frames (one disc leads with 3606 of them at ~56 bytes each).
BLANK_TRACK_MAX_BYTES = 150

_OCR_FIXES = [
    (re.compile(r"(?<![A-Za-z0-9])[|l](?=['’]|\s)"), "I"),  # bar/l misread as I
    (re.compile(r"(?<=[a-z])0(?=[a-z])"), "o"),
    (re.compile(r"[“”]"), '"'),
    (re.compile(r"[‘’]"), "'"),
    (re.compile(r"\s+"), " "),
]


def tesseract_path() -> Optional[str]:
    found = shutil.which("tesseract")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def _header_stat(tags: dict, name: str) -> Optional[int]:
    """A track statistic from the file header, when the muxer stored one.

    MakeMKV and mkvmerge write ``NUMBER_OF_FRAMES`` (often with a language
    suffix, e.g. ``NUMBER_OF_FRAMES-eng``) for every track. Reading it costs
    nothing; counting packets with ffprobe reads the entire file — 20+
    minutes for one film over a slow network share.
    """
    for key, value in (tags or {}).items():
        if key.upper().startswith(name):
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def _header_packet_count(tags: dict) -> Optional[int]:
    return _header_stat(tags, "NUMBER_OF_FRAMES")


def subtitle_packet_counts(media_path: Path) -> dict[int, dict]:
    """Per-subtitle-stream packet counts, size, codec, language and whether
    the track is labelled as commentary.

    Header statistics first (instant); a full ``-count_packets`` read only
    when any subtitle track lacks them.
    """
    def probe(count: bool) -> list[dict]:
        cmd = ["ffprobe", "-v", "error", "-select_streams", "s"]
        if count:
            cmd.append("-count_packets")
        cmd += [
            "-show_entries", "stream=index,codec_name,nb_read_packets:stream_tags"
            ":stream_disposition=comment",
            "-of", "json", str(media_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
        if proc.returncode != 0:
            return []
        return json.loads(proc.stdout or "{}").get("streams", [])

    streams = probe(count=False)
    counts = {s["index"]: _header_packet_count(s.get("tags") or {}) for s in streams}
    if streams and any(c is None for c in counts.values()):
        streams = probe(count=True)
        counts = {s["index"]: int(s.get("nb_read_packets") or 0) for s in streams}
    out = {}
    for stream in streams:
        out[stream["index"]] = {
            "codec": stream.get("codec_name"),
            "packets": int(counts.get(stream["index"]) or 0),
            "bytes": _header_stat(stream.get("tags") or {}, "NUMBER_OF_BYTES"),
            "commentary": is_commentary_track(stream),
            "language": (stream.get("tags") or {}).get("language", "").lower(),
        }
    return out


def find_image_subtitle_stream(media_path: Path, language: str = "eng") -> Optional[int]:
    """Pick the dialogue track among the image-based subtitles.

    The first substantial track in the requested language wins: forced and
    blank tracks are skipped for being too small, and commentary or trivia
    tracks lose by coming after the dialogue, however full they are.
    """
    streams = {
        index: info
        for index, info in subtitle_packet_counts(media_path).items()
        if info["codec"] in IMAGE_SUB_CODECS
    }
    if not streams:
        return None
    matching = {
        i: s for i, s in streams.items() if s["language"].startswith(language[:2])
    }
    pool = matching or streams

    def blank(info: dict) -> bool:
        size = info.get("bytes")
        return size is not None and size < info["packets"] * BLANK_TRACK_MAX_BYTES

    usable = [
        i for i in sorted(pool)
        if pool[i]["packets"] > FORCED_TRACK_MAX_PACKETS
        and not pool[i].get("commentary")
        and not blank(pool[i])
    ]
    if not usable:
        return None  # only signage/commentary present; nothing worth OCR-ing
    full = [i for i in usable if pool[i]["packets"] >= DIALOGUE_MIN_PACKETS]
    if full:
        return full[0]
    return max(usable, key=lambda i: pool[i]["packets"])


def subtitle_packet_times(media_path: Path, stream_index: int) -> list[tuple[int, int]]:
    """(start_ms, end_ms) for every packet in a subtitle stream."""
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", str(stream_index),
            "-show_entries", "packet=pts_time,duration_time",
            "-of", "csv=p=0", str(media_path),
        ],
        capture_output=True, text=True, errors="replace",
    )
    times: list[tuple[int, int]] = []
    for line in proc.stdout.splitlines():
        parts = line.split(",")
        if not parts or not parts[0]:
            continue
        try:
            start = float(parts[0])
        except ValueError:
            continue
        try:
            duration = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
        except ValueError:
            duration = 0.0
        start_ms = int(start * 1000)
        end_ms = start_ms + int(duration * 1000 or MIN_CUE_MS)
        times.append((start_ms, end_ms))
    return times


def _clean(text: str) -> str:
    text = text.replace("\n", " ").strip()
    for pattern, replacement in _OCR_FIXES:
        text = pattern.sub(replacement, text)
    return text.strip(" -—")


def _prepare(png_path: Path):
    """Composite a subtitle bitmap for OCR; None if the frame is blank."""
    import cv2
    import numpy as np

    img = cv2.imread(str(png_path), cv2.IMREAD_UNCHANGED)
    if img is None or img.ndim != 3 or img.shape[2] < 4:
        return None
    alpha = img[:, :, 3]
    if not (alpha > 0).any():
        return None  # sub2video "clear" frame: marks the end of the last cue

    mask = (alpha.astype(float) / 255)[..., None]
    on_black = (img[:, :, :3].astype(float) * mask).astype(np.uint8)
    inverted = 255 - cv2.cvtColor(on_black, cv2.COLOR_BGR2GRAY)
    return cv2.resize(
        inverted, None, fx=OCR_SCALE, fy=OCR_SCALE, interpolation=cv2.INTER_CUBIC
    )


#: Tesseract processes run at once. Each is single-threaded (OMP_THREAD_LIMIT=1),
#: so this is how many CPU cores the OCR uses.
OCR_WORKERS = 8


def ocr_subtitle_stream(
    media_path: Path,
    stream_index: int,
    progress: Optional[Callable[[float, str], None]] = None,
) -> list[Cue]:
    """Render each subtitle bitmap and OCR it into a timed cue."""
    import cv2

    tess = tesseract_path()
    if not tess:
        raise RuntimeError(
            "tesseract not found — install it (winget install UB-Mannheim.TesseractOCR) "
            "to read image-based DVD subtitles"
        )

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        # sub2video: using a subtitle stream as a filter input makes ffmpeg
        # rasterise it. Seeking breaks this, so render from the start.
        #
        # settb=1/1000 is load-bearing. -frame_pts writes the timestamp into
        # a 32-bit field; in the default microsecond timebase that overflows
        # at 2^31 us — 35.8 minutes — silently zeroing every timestamp in
        # the rest of the film. In milliseconds a 4-hour film still fits.
        # This read covers the whole film (the subtitle packets are spread
        # through it), so over a network share it's minutes, not seconds:
        # report how far it has got instead of sitting at one percentage.
        total_bytes = 0
        try:
            total_bytes = media_path.stat().st_size
        except OSError:
            pass
        duration_s = 0.0
        try:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(media_path)],
                capture_output=True, text=True, timeout=60,
            )
            duration_s = float(probe.stdout.strip() or 0)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        gb = total_bytes / 1024**3 if total_bytes else 0
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as err:
            proc = subprocess.Popen(
                [
                    "ffmpeg", "-v", "error", "-y", "-nostdin", "-progress", "pipe:1",
                    "-i", str(media_path),
                    "-filter_complex", f"[0:{stream_index}]settb=1/1000[o]", "-map", "[o]",
                    "-fps_mode", "passthrough", "-frame_pts", "1",
                    str(tmpdir / "sub_%09d.png"),
                ],
                stdout=subprocess.PIPE, stderr=err, text=True, errors="replace",
            )
            assert proc.stdout is not None
            try:
                last = 0.0
                for line in proc.stdout:
                    if not line.startswith("out_time_ms=") or not duration_s or not progress:
                        continue
                    try:
                        secs = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        continue
                    frac = min(secs / duration_s, 1.0)
                    if frac - last >= 0.01:
                        last = frac
                        progress(
                            0.45 * frac,
                            f"reading subtitle images from the film: {frac * 100:.0f}%"
                            + (f" of {gb:.1f} GB" if gb else ""),
                        )
                proc.wait()
            finally:
                if proc.poll() is None:  # cancelled mid-read
                    proc.kill()
                    proc.wait()
            err.seek(0)
            stderr_text = err.read()
        images = sorted(tmpdir.glob("sub_*.png"))
        if not images:
            raise RuntimeError(
                f"no subtitle bitmaps rendered from stream {stream_index}:\n"
                f"{stderr_text[-800:]}"
            )
        stamps = [p.stem.split("_")[1] for p in images]
        check_read_complete(
            max((int(s) for s in stamps if s.isdigit()), default=0), duration_s, stderr_text
        )

        # Prepare every bitmap first (fast, OpenCV), then OCR the non-blank
        # ones in parallel: one Tesseract process per image, run one at a
        # time, was most of an hour per film. Cues are then built in order,
        # because a blank frame ends the cue before it.
        frames: list[tuple[int, Optional[Path]]] = []
        for n, image in enumerate(images):
            try:
                start_ms = int(image.stem.split("_")[1])
            except (IndexError, ValueError):
                continue
            prepared = _prepare(image)
            if prepared is None:
                frames.append((start_ms, None))
                continue
            work = tmpdir / f"ocr_{n:06d}.png"
            cv2.imwrite(str(work), prepared)
            frames.append((start_ms, work))

        def ocr(path: Path) -> str:
            out = subprocess.run(
                [tess, str(path), "stdout", "--psm", "6", "-l", "eng"],
                capture_output=True, text=True,
                # Tesseract emits UTF-8; the Windows locale codepage would
                # mangle every curly apostrophe into "â€™".
                encoding="utf-8", errors="replace",
                env={**os.environ, "OMP_THREAD_LIMIT": "1"},  # we parallelise ourselves
            )
            return _clean(out.stdout or "")

        import concurrent.futures as cf

        todo = [path for _, path in frames if path is not None]
        texts: dict[Path, str] = {}
        workers = max(2, min(OCR_WORKERS, (os.cpu_count() or 4)))
        with cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ocr") as pool:
            futures = {pool.submit(ocr, path): path for path in todo}
            for n, fut in enumerate(cf.as_completed(futures), 1):
                texts[futures[fut]] = fut.result()
                if progress and (n % 50 == 0 or n == len(todo)):
                    progress(0.45 + 0.55 * n / max(1, len(todo)),
                             f"OCR {n}/{len(todo)} subtitle frames ({workers} at a time)")

        cues: list[Cue] = []
        for start_ms, path in frames:
            if path is None:
                # sub2video emits a blank frame when a cue stops being shown
                if cues:
                    cues[-1].endMs = max(cues[-1].startMs + MIN_CUE_MS, start_ms)
                continue
            text = texts.get(path, "")
            if text:
                cues.append(Cue(start_ms, start_ms + MAX_CUE_MS, text))

    for cue in cues:
        cue.endMs = min(max(cue.endMs, cue.startMs + MIN_CUE_MS), cue.startMs + MAX_CUE_MS)
    return cues
