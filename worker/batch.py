"""Batch-analyze a library.

Runs the cheap engines before the expensive one, writes a merged
`<name>.cleanmedia.json` per film, and skips work that is already done — so
re-running after adding films, or after an interruption, costs only the new
work.

    uv run python -m worker.batch "movies/*.mkv"
    uv run python -m worker.batch --engines subtitles "movies/*.mkv"
    uv run python -m worker.batch --host http://100.95.155.5:11434 movies/
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
from pathlib import Path

from .engines import ENGINES
from .models import Segment, Timeline
from .review import merge_segments
from .store import media_fingerprint

VIDEO_SUFFIXES = {".mkv", ".mp4", ".avi", ".m4v", ".webm", ".mov"}
# Cheapest and most accurate first: if the audio work is done, a crash
# during the long visual pass still leaves something useful behind.
DEFAULT_ENGINES = ("subtitles", "vlm")


def discover(patterns: list[str]) -> list[Path]:
    found: list[Path] = []
    for pattern in patterns:
        path = Path(pattern)
        if path.is_dir():
            found += [p for p in sorted(path.rglob("*")) if p.suffix.lower() in VIDEO_SUFFIXES]
        elif path.is_file():
            found.append(path)
        else:
            found += [Path(p) for p in sorted(glob.glob(pattern)) if Path(p).is_file()]
    # A rendered copy is an output, never an input.
    from .cleancopy import is_clean_copy

    return [
        p for p in dict.fromkeys(found)
        if "(Clean)" not in p.name and not is_clean_copy(p)
    ]


def analyze_one(
    media: Path, engines: list[str], options: dict, force: bool
) -> Timeline | None:
    from .review import load_timeline

    existing = load_timeline(media)  # raises on a corrupt sidecar: never overwrite one
    prior: list[Segment] = existing.segments if existing else []
    present = {s.engine for s in prior}

    fingerprint = media_fingerprint(media)
    fresh: list[Segment] = []
    # Engines that actually re-ran; only their prior findings are replaced.
    ran: set[str] = set()
    for name in engines:
        if name in present and not force:
            cached = sum(1 for s in prior if s.engine == name)
            print(f"    {name}: {cached} segment(s) (cached)", flush=True)
            continue

        engine = ENGINES[name]
        started = time.time()
        last = [""]

        def progress(frac, stage, _last=last):
            if stage and stage != _last[0]:
                print(f"    {name}: {stage}", flush=True)
                _last[0] = stage

        try:
            timeline, _ = engine.analyze(media, fingerprint, options.get(name, {}), progress)
        except Exception as exc:  # noqa: BLE001 — one bad film must not stop the batch
            print(f"    {name}: FAILED — {exc}", flush=True)
            continue

        elapsed = time.time() - started
        print(
            f"    {name}: {len(timeline.segments)} segment(s) in {elapsed / 60:.1f} min",
            flush=True,
        )
        fresh += timeline.segments
        ran.add(name)

    # Merge rather than overwrite: findings from engines that did not run,
    # and anything added by hand, must survive a re-analysis. Re-read the
    # sidecar now, under the shared lock: a pass can run for hours, and any
    # decision a reviewer made meanwhile is in the file, not in ``prior``.
    from .review import SIDECAR_LOCK, save_timeline

    with SIDECAR_LOCK:
        current = load_timeline(media)
        latest = current.segments if current else []
        floor = current.nextSegmentId if current else 0
        merged = merge_segments(latest, fresh, ran, floor)
        if not merged:
            return None
        timeline = Timeline(
            mediaFingerprint=fingerprint,
            segments=merged,
            nextSegmentId=max(floor, max(s.id for s in merged) + 1),
        )
        save_timeline(media, timeline)  # temp file + atomic replace
    return timeline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", help="files, folders or globs")
    parser.add_argument("--engines", default=",".join(DEFAULT_ENGINES))
    parser.add_argument("--host", help="Ollama base URL for the vlm engine")
    parser.add_argument(
        "--hosts",
        help="comma-separated Ollama base URLs to fan the visual pass across "
        "(e.g. two machines' GPUs); overrides --host",
    )
    parser.add_argument("--model", default="qwen3-vl:4b-instruct")
    parser.add_argument("--max-gap", type=float, default=6.0)
    parser.add_argument("--min-samples", type=int, default=1)
    parser.add_argument("--force", action="store_true", help="ignore cached results")
    parser.add_argument(
        "--worker-url",
        default=os.environ.get("CLEANMEDIA_WORKER_URL", "http://127.0.0.1:8765"),
        help="base URL of a running worker to nudge into refreshing its review "
        "grid when the batch finishes (default: %(default)s, or $CLEANMEDIA_WORKER_URL). "
        "Set this when the batch runs on a different host than the worker — "
        "otherwise the review grid can show freshly analyzed films as "
        "unanalyzed for up to 30 minutes.",
    )
    args = parser.parse_args(argv)

    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    unknown = [e for e in engines if e not in ENGINES]
    if unknown:
        parser.error(f"unknown engine(s): {unknown}; available: {sorted(ENGINES)}")

    options = {
        "subtitles": {"includeMild": True, "includeBlasphemy": True},
        "whisper": {"includeMild": True, "includeBlasphemy": True},
        "vlm": {
            "model": args.model,
            "maxGapS": args.max_gap,
            "minSamples": args.min_samples,
            **(
                {"hosts": [h.strip() for h in args.hosts.split(",") if h.strip()]}
                if args.hosts
                else {"host": args.host} if args.host else {}
            ),
        },
    }

    films = discover(args.paths)
    if not films:
        print("no video files matched", file=sys.stderr)
        return 1

    print(f"{len(films)} file(s); engines: {', '.join(engines)}\n", flush=True)
    started = time.time()
    for n, media in enumerate(films, 1):
        print(f"[{n}/{len(films)}] {media.name}", flush=True)
        try:
            timeline = analyze_one(media, engines, options, args.force)
        except Exception as exc:  # noqa: BLE001 — one bad film must not stop the batch
            print(f"    FAILED — {exc}", flush=True)
            continue
        if timeline:
            actions = {}
            for segment in timeline.segments:
                actions[segment.recommendedAction] = actions.get(segment.recommendedAction, 0) + 1
            print(f"    -> {len(timeline.segments)} finding(s) {actions}\n", flush=True)
        else:
            print("    -> nothing found\n", flush=True)

    print(f"done in {(time.time() - started) / 3600:.1f} h", flush=True)

    # Nudge a running worker to rebuild its media index, so the review grid
    # shows these freshly written sidecars now instead of after its TTL.
    # Best-effort: the worker may not be running, and that is fine.
    _ping_reindex(args.worker_url)
    return 0


def _ping_reindex(worker_url: str) -> None:
    import urllib.request

    try:
        req = urllib.request.Request(
            f"{worker_url.rstrip('/')}/api/reindex", data=b"", method="POST"
        )
        with urllib.request.urlopen(req, timeout=60):
            print("    (asked the worker to refresh its review grid)", flush=True)
    except Exception as exc:
        # No worker there, or it is busy — the TTL will catch up. But this is
        # also what a wrong --worker-url looks like (e.g. batch run on a
        # different host than the worker), which silently leaves the review
        # grid showing these films as unanalyzed for up to 30 minutes — so
        # say why, instead of failing silently.
        print(f"    (could not reach the worker at {worker_url} to refresh its "
              f"review grid: {exc}; it will catch up within 30 min, or POST "
              f"/api/reindex yourself)", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
