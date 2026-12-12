"""Clean Media Worker API (FastAPI).

Run: uv run uvicorn worker.main:app --host 0.0.0.0 --port 8765
"""

from __future__ import annotations

import logging
import os
import platform
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic import BaseModel
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

from . import API_VERSION, __version__
from .logging_config import configure_logging, get_logger, tame_uvicorn_loggers

# Configure logging before anything else imports/logs, so import-time messages
# (engine load, model warm-up) land in the same format and file.
_LOG_FILE = configure_logging()
log = get_logger("api")

from .engines import ENGINES
from .engines.verify_engine import VerifyEngine
from .models import (
    BulkApproval,
    Job,
    JobBrief,
    JobCreate,
    JobStatus,
    MediaStatus,
    PauseRequest,
    RenderRequest,
    ReorderRequest,
    Segment,
    SegmentCreate,
    SegmentMerge,
    SegmentPatch,
    StatusRequest,
    Timeline,
)
from . import schedule
from . import settings as worker_settings
from . import update
from .cleancopy import is_clean_copy, render_plan
from .queue import JobQueue
from .schedule import Schedule, ScheduleView
from .settings import SettingsView, WorkerSettings
from .review import (
    CLIP_PAD_S,
    browse_dir,
    build_clip,
    build_filmstrip,
    build_peaks,
    build_preview_clip,
    build_scrub_audio,
    create_segment,
    delete_segment,
    grab_thumbnail,
    library_view,
    load_timeline,
    review_target,
    media_roots,
    merge_into_one,
    render_landing,
    render_page,
    media_runtime_ms,
    resolve_media,
    set_approvals,
    sidecar_exists,
    sidecar_for,
    stream_command,
    update_segment,
    warm_media_index,
)
from .store import DATA_DIR, Store, media_fingerprint

@asynccontextmanager
async def _lifespan(app: FastAPI):
    _log_startup_banner()
    yield


app = FastAPI(title="Clean Media Worker", version=__version__, lifespan=_lifespan)

store = Store()
jobs = JobQueue(store)


# GET endpoints the UI/plugin poll on a timer — logged at DEBUG so a normal INFO
# log isn't drowned by the review grid refreshing every few seconds.
_QUIET_GET_PREFIXES = (
    "/api/status", "/api/jobs", "/api/health", "/api/segments",
    "/api/thumbnail", "/api/filmstrip", "/api/peaks", "/api/clip",
    "/api/update/status",
)

# Negative-lookup cache for /api/segments. The plugin polls this endpoint for
# every item a client plays; for an unanalyzed film there is no timeline, and
# `timeline_for` reaches that verdict by fingerprinting the media — a 24 MB read
# off the (often NAS) share, per poll. A client playing an unanalyzed film hits
# it ~1/sec, so we cache the "no analysis" answer briefly, keyed by the exact
# path the caller repeats, and short-circuit before touching the NAS. The TTL is
# short so a film that finishes analyzing starts serving segments within seconds;
# /api/reindex also clears it for an immediate refresh.
_SEGMENTS_NEG_TTL_S = 30.0
_segments_neg_cache: dict[str, float] = {}  # request path -> monotonic time cached
_segments_neg_lock = threading.Lock()


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Log every request with its status and how long it took.

    Mutations and errors log at INFO/WARNING so they stand out; routine GET
    polling logs at DEBUG. A slow request (>1s) is always surfaced at INFO so a
    stall is visible without turning on DEBUG.
    """
    started = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        elapsed_ms = (time.monotonic() - started) * 1000
        log.exception(
            "%s %s -> unhandled error after %.0fms",
            request.method, request.url.path, elapsed_ms,
        )
        raise
    elapsed_ms = (time.monotonic() - started) * 1000

    path = request.url.path
    quiet = request.method == "GET" and any(
        path.startswith(p) for p in _QUIET_GET_PREFIXES
    )
    if response.status_code >= 500:
        level = logging.ERROR
    elif response.status_code == 404 and quiet:
        # Expected for the plugin's polling endpoints: an unanalyzed film has no
        # segments/thumbnail yet, and a client playing it polls ~1/sec. Keep
        # these at DEBUG so they don't bury real warnings — but still surface a
        # pathologically slow one (a cold NAS walk) at INFO.
        level = logging.INFO if elapsed_ms >= 3000 else logging.DEBUG
    elif response.status_code >= 400:
        level = logging.WARNING
    elif quiet and elapsed_ms < 1000:
        level = logging.DEBUG
    else:
        level = logging.INFO
    log.log(
        level, "%s %s -> %d (%.0fms)",
        request.method, path, response.status_code, elapsed_ms,
    )
    return response


def _log_startup_banner() -> None:
    tame_uvicorn_loggers()
    roots = ", ".join(str(r) for r in media_roots()) or "(none — using bundled movies/ test folder)"
    gpu = _gpu_info()
    gpu_desc = gpu.get("name", "none") if gpu.get("available") else "none (CPU only)"
    sched = schedule.view()
    log.info("Clean Media Worker %s starting", __version__)
    log.info("  platform : %s", platform.platform())
    log.info("  gpu      : %s", gpu_desc)
    log.info("  engines  : %s", ", ".join(ENGINES) or "(none)")
    log.info("  media    : %s", roots)
    log.info("  data dir : %s", DATA_DIR)
    log.info("  log file : %s", _LOG_FILE or "(console only)")
    log.info(
        "  schedule : %s",
        f"restricted (now {sched.now}, allowed={sched.allowedNow})"
        if sched.schedule.enabled else "unrestricted (runs whenever queued)",
    )


def _warm_media_index_logged() -> None:
    log.info("media index: warming (walking media roots)...")
    started = time.monotonic()
    try:
        warm_media_index()
        log.info("media index: ready in %.1fs", time.monotonic() - started)
    except Exception:
        log.exception("media index: warm-up failed")


# Build the media-path index in the background at startup (overlapping model
# load) so the first review-grid /api/status doesn't wait on a cold walk of a
# large NAS share and time out the plugin.
threading.Thread(
    target=_warm_media_index_logged, name="media-index-warm", daemon=True
).start()
ENGINES["vlm"].health()  # starts the background Ollama probe now

# Keep the "update available" cache fresh so /api/health never blocks on
# GitHub. No-op in tests (see CLEANMEDIA_UPDATE_CHECK in worker/update.py).
update.start_background_checker()


def _gpu_info() -> dict:
    try:
        import torch

        if torch.cuda.is_available():
            return {"available": True, "name": torch.cuda.get_device_name(0)}
        return {"available": False}
    except Exception:
        return {"available": False}


@app.get("/api/health")
def health() -> dict:
    upd = update.status()
    return {
        "status": "ok",
        "version": __version__,
        "apiVersion": API_VERSION,
        "platform": platform.platform(),
        "gpu": _gpu_info(),
        "engines": {name: eng.health() for name, eng in ENGINES.items()},
        "queueSize": jobs.queue_size(),
        "paused": jobs.is_paused(),
        # "credit" while Claude jobs are held because the credit ran out.
        "claudeHold": jobs.cloud_hold(),
        # The configured media roots, so tools (e.g. the clean-copy migration)
        # can discover where films live without re-deriving service config.
        "mediaRoots": [str(r) for r in media_roots()],
        # From update.py's cache (no network call here) — the settings page
        # shows this passively and offers a one-click "Update now".
        "updateAvailable": upd["updateAvailable"],
        "latestVersion": upd["latestVersion"],
    }


@app.get("/api/update/status")
def update_status() -> dict:
    """Cached update check + any in-progress apply's status."""
    return update.status()


@app.post("/api/update/check")
def update_check() -> dict:
    """Force a fresh GitHub check now, instead of waiting for the timer."""
    return update.check_now()


@app.post("/api/update/apply")
def update_apply() -> dict:
    """Kick off installing the latest release. Never applies on its own —
    only ever called from an explicit "Update now" click."""
    try:
        update.begin_apply()
    except update.UpdateInProgress as exc:
        raise HTTPException(409, str(exc))
    except update.NoUpdateAvailable as exc:
        raise HTTPException(400, str(exc))
    return {"status": "updating"}


@app.get("/api/schedule", response_model=ScheduleView)
def get_schedule() -> ScheduleView:
    """The analysis schedule, plus whether analysis is allowed right now."""
    return schedule.view()


@app.put("/api/schedule", response_model=ScheduleView)
def put_schedule(new: Schedule) -> ScheduleView:
    """Replace the analysis schedule (edited from the Jellyfin settings page)."""
    saved = schedule.set_schedule(new)
    if saved.enabled:
        tz = saved.tz or "worker-local"
        enabled_days = ", ".join(
            f"{schedule.DAY_NAMES[i]} {d.start // 60:02d}:{d.start % 60:02d}-"
            f"{d.end // 60:02d}:{d.end % 60:02d}"
            for i, d in enumerate(saved.days) if d.enabled
        )
        log.info("schedule updated: restricted [%s] in %s", enabled_days or "no days", tz)
    else:
        log.info("schedule updated: unrestricted (analysis runs whenever queued)")
    return schedule.view()


@app.get("/api/settings", response_model=SettingsView)
def get_worker_settings() -> SettingsView:
    """Worker-owned settings the Settings/Advanced tabs edit: media roots,
    VLM guidance/hosts, and the policy/profanity toggles. Every field here
    is read live by its call site, so a save takes effect on the next
    queued job — no worker restart needed."""
    return worker_settings.view()


@app.put("/api/settings", response_model=SettingsView)
def put_worker_settings(body: dict) -> SettingsView:
    """Update settings. Fields the caller didn't send keep their stored value:
    an older plugin page that doesn't know a newer field must not silently
    reset it to its default every time it saves."""
    from pydantic import ValidationError

    merged = {**worker_settings.get_settings().model_dump(), **body}
    try:
        new = WorkerSettings.model_validate(merged)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False))
    saved = worker_settings.set_settings(new)
    extra_words = len([w for w in saved.profanityExtraWords.split(",") if w.strip()])
    log.info(
        "settings updated: mediaRoots=%s vlmHosts=%s guidanceOverrides=%d "
        "flags(shirtless=%s,underwear=%s,kissing=%s) "
        "profanity(mild=%s,blasphemy=%s,extraWords=%d)",
        saved.mediaRoots or "(NOT SET — falling back to env/movies/)",
        saved.vlmHosts or "(env/default)",
        len(saved.vlmGuidance),
        saved.flagMaleShirtless, saved.flagUnderwear, saved.flagAnyKissing,
        saved.profanityIncludeMild, saved.profanityIncludeBlasphemy, extra_words,
    )
    return worker_settings.view()


@app.get("/api/browse")
def browse_media_roots(path: str = "") -> dict:
    """List subdirectories of ``path``, for the plugin's media-roots folder
    picker — the plugin's browser is often on a different machine from the
    worker, so this browses the worker's own filesystem over the API rather
    than needing a native file dialog (same approach Sonarr/Radarr/Plex use)."""
    try:
        return browse_dir(path)
    except NotADirectoryError:
        raise HTTPException(404, f"not a directory: {path}")
    except PermissionError:
        raise HTTPException(403, f"permission denied: {path}")


@app.get("/api/capabilities")
def capabilities() -> dict:
    return {
        "engines": [
            {
                "name": name,
                "version": eng.version(),
                **eng.capabilities(),
            }
            for name, eng in ENGINES.items()
        ]
    }


@app.post("/api/jobs", response_model=Job, status_code=201)
def create_job(req: JobCreate) -> Job:
    # Jellyfin submits its own mount path (e.g. /media/Marvel/Film.mkv); map it
    # to the local file the worker can actually open, exactly as /api/status and
    # /api/segments do. Without this, analysis 404s for every non-local path.
    resolved = resolve_media(req.mediaPath)
    if resolved is not None:
        req.mediaPath = str(resolved)
    try:
        return jobs.submit(req)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


#: How many finished jobs the queue poll shows before they age out of view.
#: The plugin's queue tab polls this every few seconds forever, so an
#: unbounded history would make every poll's payload (and the "recent" list
#: it renders) grow for as long as the worker keeps running.
RECENT_JOBS_LIMIT = 20


@app.get("/api/jobs", response_model=list[Job])
def list_jobs() -> list[Job]:
    return store.list_jobs(recent_terminal=RECENT_JOBS_LIMIT)


@app.post("/api/jobs/cancel-all")
def cancel_all_jobs() -> dict:
    """Stop the whole batch: cancel every queued or running job at once."""
    return {"cancelled": jobs.cancel_all()}


@app.post("/api/jobs/reorder", response_model=list[Job])
def reorder_jobs(req: ReorderRequest) -> list[Job]:
    """Set the run order of the queued jobs, front-first, by id.

    Only queued/rendering jobs are repositioned; the running job and terminal
    jobs are left where they are, so a running pass is never interrupted. The
    updated job list is returned so the UI re-renders from stored truth.
    """
    return jobs.reorder(req.ids)


@app.post("/api/jobs/pause")
def pause_queue(req: PauseRequest) -> dict:
    """Hold or release the start of the next job (never preempts a running one)."""
    return {"paused": jobs.set_paused(req.paused), "queueSize": jobs.queue_size()}


@app.get("/api/jobs/{job_id}", response_model=Job)
def get_job(job_id: str) -> Job:
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(404, f"job {job_id} not found")
    return job


@app.delete("/api/jobs/{job_id}", status_code=204)
def delete_job(job_id: str) -> None:
    # Cancel first so a running pass actually stops — deleting the row alone is
    # undone when the job next saves progress. If it was not active, forget it.
    if jobs.cancel(job_id):
        return
    if not store.delete_job(job_id):
        raise HTTPException(404, f"job {job_id} not found")


@app.get("/api/jobs/{job_id}/segments", response_model=Timeline)
def get_segments(job_id: str) -> Timeline:
    timeline = store.get_timeline(job_id)
    if not timeline:
        raise HTTPException(404, f"no timeline for job {job_id}")
    return timeline


@app.patch("/api/jobs/{job_id}/segments/{segment_id}", response_model=Segment)
def patch_segment(job_id: str, segment_id: int, patch: SegmentPatch) -> Segment:
    kwargs = {}
    if "approved" in patch.model_fields_set:
        kwargs["approved"] = patch.approved
    if "recommendedAction" in patch.model_fields_set:
        kwargs["action"] = patch.recommendedAction
    seg = store.patch_segment(job_id, segment_id, **kwargs)
    if not seg:
        raise HTTPException(404, f"segment {segment_id} not found in job {job_id}")
    return seg


@app.get("/api/library")
def library(q: str = "", limit: int = 50, offset: int = 0) -> dict:
    """The review switcher's library view. No ``q``: the work-list (analyzed
    films, needs-review first, then reviewed). With ``q``: fuzzy search over every
    video in every collection, including unanalyzed ones (which open for manual
    review). Each item carries its review status and undecided count."""
    return library_view(q, max(1, min(limit, 200)), max(0, offset))


@app.get("/api/review", response_class=HTMLResponse)
def review_page(path: str = "") -> HTMLResponse:
    """Administrator review UI.

    With no ``path`` it serves a landing page to browse/search the whole library
    and open any film (the entry point the plugin links to). With a ``path`` it
    opens the Studio for that film — for ANY existing video, even one with no
    analysis yet, so it can be reviewed by hand: scrub, add cuts at the playhead,
    set actions. The `.cleanmedia.json` sidecar is created on the first added
    segment, so analysis is an optional head-start, not a prerequisite.
    """
    if not path.strip():
        return HTMLResponse(render_landing())
    media = resolve_media(path)
    if media is None:
        literal = Path(path)
        media = literal if literal.is_file() else None
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    # A clean copy holds no decisions of its own — it is rebuilt from the film's
    # approvals on every render — so reviewing one reviews the film.
    media = review_target(media)
    try:
        timeline = load_timeline(media)
    except Exception as exc:
        # A malformed sidecar (hand-edited, or a write cut short) must not 500
        # with a bare stack trace, and must not silently open an empty Studio
        # either — saving from there would overwrite the damaged file with an
        # empty one, destroying findings that may still be hand-recoverable
        # (the JSON is often intact but for one stray character). Surface the
        # problem and the exact file to fix, matching how the library grid
        # already reports this sidecar as "corrupt" rather than crashing.
        log.exception("unreadable sidecar for %s", media)
        raise HTTPException(
            500,
            f"{sidecar_for(media)} exists but failed to parse ({exc}). Fix or "
            "remove it, then reload — the film's video is untouched.",
        ) from exc
    if timeline is None:
        # No analysis — open an empty Studio for manual review. The real
        # fingerprint is written when the first segment is added (create_segment).
        timeline = Timeline(mediaFingerprint="", segments=[])
    return HTMLResponse(render_page(media, timeline))


@app.get("/api/thumbnail")
def thumbnail(path: str, ms: int) -> Response:
    # resolve_media, not Path: callers include the Jellyfin plugin, which
    # knows the film by its own mount path.
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    jpeg = grab_thumbnail(media, ms)
    if not jpeg:
        raise HTTPException(500, f"could not extract a frame at {ms}ms")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})


@app.get("/api/clip")
def clip(
    path: str,
    startMs: int,
    endMs: int,
    pad: float = CLIP_PAD_S,
    mute: bool = False,
    voice: bool = False,
) -> FileResponse:
    """A short, browser-playable clip around a finding, for review.

    With mute=true the flagged span is silenced, so a reviewer can hear the
    scene as it will play once the finding is acted on — the way to confirm a
    profanity mute lands on the word. With voice=true only the vocals are
    removed across the span (Demucs), so the reviewer hears the voice-only mute
    — the word gone, the music playing through.
    """
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    built = build_clip(media, startMs, endMs, pad, mute, voice)
    if built is None:
        raise HTTPException(500, "could not build clip")
    return FileResponse(built, media_type="video/mp4")


def _parse_spans(text: str) -> list[tuple[int, int]]:
    """Parse "a-b,a-b" ms spans from a query param; skip anything malformed."""
    spans: list[tuple[int, int]] = []
    for part in text.split(",") if text else []:
        a, _, b = part.partition("-")
        try:
            spans.append((int(a), int(b)))
        except ValueError:
            continue
    return spans


@app.get("/api/preview_clip")
def preview_clip(
    path: str, startMs: int, endMs: int,
    cut: str = "", mute: str = "", blur: str = "", voice: str = "",
) -> FileResponse:
    """A cleaned preview of a window [startMs, endMs]: the ``cut`` spans are
    removed (their footage never transcoded), the ``mute`` spans silenced, the
    ``voice`` spans have just their vocals removed (Demucs), and the ``blur`` spans
    blurred, so the review page can play the window as the viewer will experience
    it — with every applicable decision applied, not just one finding. Spans are
    comma-separated absolute-ms ``a-b`` pairs.
    """
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    built = build_preview_clip(
        media, startMs, endMs, _parse_spans(cut), _parse_spans(mute),
        _parse_spans(blur), _parse_spans(voice),
    )
    if built is None:
        raise HTTPException(500, "could not build preview clip")
    return FileResponse(built, media_type="video/mp4")


@app.get("/api/stream")
async def stream(
    request: Request, path: str, startMs: int = 0, cut: str = "", mute: str = "", blur: str = ""
) -> StreamingResponse:
    """Whole-film continuous playback (Phase 2): a live, browser-playable stream
    of the film from ``startMs`` to the end, transcoded on the fly to fragmented
    MP4 — so the reviewer can hold play and watch the film run across scenes, not
    just per-scene clips.

    With no ``cut``/``mute`` it is the original audio/picture (Normal; the page
    mutes the element for Muted). With them (Cleaned) the approved skips are cut
    out and mutes silenced **live over the whole remaining film** — the
    verify-the-invariant preview at film scale. Spans are comma-separated
    absolute-ms ``a-b`` pairs, as for ``/api/preview_clip``.

    Seeking is the page's job: it reloads this endpoint from a new ``startMs``.
    Each stream owns one ffmpeg process, killed when the client disconnects (the
    page swaps ``src``) so a re-seek never leaves a transcode running.
    """
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    timeline = load_timeline(media)
    runtime = media_runtime_ms(media, timeline) if timeline else startMs + 3_600_000
    if startMs >= runtime:
        raise HTTPException(416, "start past end of film")
    cmd = stream_command(
        media, startMs, runtime, _parse_spans(cut), _parse_spans(mute), _parse_spans(blur)
    )
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)

    async def pump():
        # Async so a client disconnect (the page swaps src to re-seek) runs the
        # finally promptly and kills ffmpeg — an orphaned transcode would steal
        # the GPU the analysis passes need. The disconnect check at the top of
        # the loop breaks us out at most one read after the client goes away.
        try:
            while True:
                if await request.is_disconnected():
                    break
                chunk = await run_in_threadpool(proc.stdout.read, 64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.stdout.close()
            except Exception:
                pass
            await run_in_threadpool(proc.wait)

    # No-store: the stream is live and offset-specific; caching it would break the
    # page's startMs→film-time mapping on a re-seek.
    return StreamingResponse(
        pump(), media_type="video/mp4", headers={"Cache-Control": "no-store"}
    )


@app.get("/api/scrub_audio")
def scrub_audio(path: str, startMs: int, endMs: int) -> FileResponse:
    """A compact mono WAV of [startMs, endMs] for the page's live scrub-audio —
    decoded once with WebAudio, then grains are played at the drag position so a
    reviewer hears the film as they scrub to find an edit point."""
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    built = build_scrub_audio(media, startMs, endMs)
    if built is None:
        raise HTTPException(500, "could not extract scrub audio")
    return FileResponse(
        built, media_type="audio/wav", headers={"Cache-Control": "max-age=3600"}
    )


@app.get("/api/peaks")
def peaks(path: str, startMs: int, endMs: int, pad: float = CLIP_PAD_S) -> dict:
    """Waveform peaks for the ±pad window around a finding, for the timing editor."""
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    result = build_peaks(media, startMs, endMs, pad)
    if result is None:
        raise HTTPException(500, "could not read audio peaks")
    return result


@app.get("/api/filmstrip")
def filmstrip(path: str, startMs: int, endMs: int, pad: float = CLIP_PAD_S) -> Response:
    """Tiled filmstrip of the ±pad window, for the visual timing editor."""
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    jpeg = build_filmstrip(media, startMs, endMs, pad)
    if not jpeg:
        raise HTTPException(500, "could not build filmstrip")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})


@app.patch("/api/segments", response_model=Timeline)
def approve_segments(path: str, req: BulkApproval) -> Timeline:
    """Apply one decision to many findings at once, by media path.

    The review UI calls this when a reviewer bulk-approves or -rejects the
    findings currently on screen — e.g. every instance of one profane word.
    One request, one sidecar write; see `set_approvals` for why that matters.
    """
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    set_approvals(media, req.ids, req.approved)
    timeline = load_timeline(media)
    if timeline is None:
        raise HTTPException(404, f"no analysis found for {media}")
    return timeline


@app.post("/api/segments/merge", response_model=Timeline)
def merge_segments_endpoint(path: str, req: SegmentMerge) -> Timeline:
    """Combine several findings into one segment spanning them all, by media path.

    The review UI calls this to collapse a run of adjacent detections (a scene
    the visual pass flagged shot by shot) into a single approved skip. The
    originals are removed and replaced by one MANUAL_ENGINE finding.
    """
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    if merge_into_one(media, req.ids, req.recommendedAction, req.approved) is None:
        raise HTTPException(400, "need at least two existing findings to merge")
    timeline = load_timeline(media)
    assert timeline is not None
    return timeline


@app.patch("/api/segments/{segment_id}", response_model=Timeline)
def approve_segment(segment_id: int, path: str, patch: SegmentPatch) -> Timeline:
    """Approve, reject or retime a finding, by media path rather than job id.

    This is what the review UI calls. Approved findings are the only ones
    the Jellyfin plugin will skip or a render will act on.

    Only fields actually sent are applied: `approved: null` means "clear the
    decision", which is different from "not mentioned".
    """
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")

    changes = {}
    sent = patch.model_fields_set
    if "approved" in sent:
        changes["approved"] = patch.approved
    if "startMs" in sent and patch.startMs is not None:
        changes["start_ms"] = patch.startMs
    if "endMs" in sent and patch.endMs is not None:
        changes["end_ms"] = patch.endMs
    if "recommendedAction" in sent and patch.recommendedAction is not None:
        changes["action"] = patch.recommendedAction
    if "reasoning" in sent:
        changes["reasoning"] = patch.reasoning or ""
    if "category" in sent and patch.category is not None:
        changes["category"] = patch.category

    if update_segment(media, segment_id, **changes) is None:
        raise HTTPException(404, f"segment {segment_id} not found for {media}")
    timeline = load_timeline(media)
    assert timeline is not None
    return timeline


def timeline_for(media: Path) -> Timeline | None:
    """Every finding for a film, merged across engines, or None if unanalyzed.

    Prefers the sidecar, which is where review decisions are written, and
    falls back to merging job timelines for media analyzed before a sidecar
    existed.
    """
    sidecar = media.with_name(media.stem + ".cleanmedia.json")
    if sidecar.is_file():
        return Timeline.model_validate_json(sidecar.read_text(encoding="utf-8"))

    fingerprint = media_fingerprint(media)
    merged: list[Segment] = []
    for job in store.list_jobs():
        if job.mediaFingerprint != fingerprint:
            continue
        found = store.get_timeline(job.id)
        if found:
            merged.extend(found.segments)
    if not merged:
        return None
    merged.sort(key=lambda s: s.startMs)
    for i, segment in enumerate(merged, 1):
        segment.id = i
    return Timeline(mediaFingerprint=fingerprint, segments=merged)


def _has_clean_copy(media: Path, film_jobs: list[Job]) -> bool:
    """Whether a rendered clean copy of this film exists on disk.

    Checks any render job's recorded output first, then the two default
    locations a render writes to — the version-style ``<folder> - Clean`` file
    next to the original, and the older ``cleaned/`` subfolder — so a clean copy
    still counts even after its render job has been cleared from the queue. The
    first existing path short-circuits, and a NAS stat that throws is treated as
    "not there" rather than failing the whole status request.
    """
    candidates: list[Path] = [
        Path(j.renderedPath)
        for j in film_jobs
        if j.status == JobStatus.rendered and j.renderedPath
    ]
    if is_clean_copy(media):
        # Reviewing the clean copy itself is normal — a missed word is usually
        # found while watching it — and then the clean copy is the open file,
        # not a sibling to go looking for.
        return True
    candidates.append(media.parent / f"{media.parent.name} - Clean{media.suffix}")
    candidates.append(media.parent / "cleaned" / f"{media.stem} (Clean){media.suffix}")
    for path in candidates:
        try:
            if path.exists():
                return True
        except OSError:
            pass
    return False


@app.delete("/api/segments/{segment_id}", response_model=Timeline)
def remove_segment(segment_id: int, path: str) -> Timeline:
    """Delete a finding outright, so noise does not accumulate."""
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    if not delete_segment(media, segment_id):
        raise HTTPException(404, f"segment {segment_id} not found for {media}")
    timeline = timeline_for(media)
    assert timeline is not None
    return timeline


@app.post("/api/segments", response_model=Segment, status_code=201)
def add_segment(path: str, req: SegmentCreate) -> Segment:
    """Add a finding the engines missed."""
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    segment = create_segment(
        media,
        req.startMs,
        req.endMs,
        req.category,
        req.recommendedAction,
        req.approved,
        req.reasoning,
    )
    if segment is None:
        raise HTTPException(500, f"could not add a finding for {media}")
    return segment


# ---------- Claude: guide notes, cost estimate, spend ----------


def _film_or_404(path: str) -> Path:
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    return media


def _guide_links(media: Path) -> dict[str, str]:
    """Search links to the parents' guides. Their terms don't allow fetching
    the text automatically, so the page links out and the admin pastes."""
    from urllib.parse import quote_plus

    title = media.parent.name if media.parent.name else media.stem
    q = quote_plus(title)
    return {
        "IMDb parents guide": f"https://www.imdb.com/find/?q={q}&s=tt&ttype=ft",
        "Kids-In-Mind": f"https://www.google.com/search?q={q}+site%3Akids-in-mind.com",
        "Common Sense Media": f"https://www.commonsensemedia.org/search/{quote_plus(title)}",
        "Plugged In": f"https://www.google.com/search?q={q}+site%3Apluggedin.com",
    }


class GuideBody(BaseModel):
    text: str = ""


@app.get("/api/guide")
def get_guide(path: str) -> dict:
    from .guide import MAX_CHARS, load_guide

    media = _film_or_404(path)
    return {"text": load_guide(media), "maxChars": MAX_CHARS, "links": _guide_links(media)}


@app.put("/api/guide")
def put_guide(path: str, body: GuideBody) -> dict:
    from .guide import save_guide

    media = _film_or_404(path)
    text = save_guide(media, body.text)
    log.info("guide notes %s for %s (%d chars)", "saved" if text else "cleared", media.name, len(text))
    return {"text": text}


#: Engines whose findings can be re-derived from what they already saved
#: (frame observations, the dialogue read) when the filters change.
_REAPPLY_ENGINES = ("vlm", "dialogue")


def _reapply_film(media: Path) -> list[dict]:
    """Queue a no-cost re-apply of each re-appliable pass this film has
    completed, with the same options it ran with. Sends nothing to Claude."""
    queued = []
    latest: dict[str, Job] = {}
    for j in jobs.store.list_jobs():  # newest first
        if j.mediaPath == str(media) and j.engine in _REAPPLY_ENGINES and j.status == JobStatus.completed:
            latest.setdefault(j.engine, j)
    for engine, prior in latest.items():
        options = {
            k: v for k, v in prior.options.items()
            if k not in ("restart", "forceTranscribe", "reapply")
        }
        options["reapply"] = True
        if engine == "vlm":
            # Re-apply reads the observations of the scan that actually ran.
            # Jobs from before the backend option existed were local scans;
            # without this, the current default (Claude) was filled in and
            # the re-apply looked for observations that were never made.
            options["backend"] = prior.options.get("backend") or "local"
        try:
            job = jobs.submit(JobCreate(mediaPath=str(media), engine=engine, options=options))
            queued.append({"engine": engine, "jobId": job.id})
        except (FileNotFoundError, ValueError) as exc:
            queued.append({"engine": engine, "error": str(exc)})
    return queued


@app.post("/api/reapply")
def reapply_film(path: str) -> dict:
    """Re-derive one film's findings with the current filters (no new scan)."""
    media = _film_or_404(path)
    return {"queued": _reapply_film(media)}


@app.post("/api/reapply-all")
def reapply_all() -> dict:
    """Re-derive every analyzed film's findings with the current filters.

    What the Advanced tab calls after a filter is ticked or unticked: frames
    and dialogue were already checked for everything, so this costs nothing
    and finishes in seconds per film.
    """
    items = library_view(limit=100000)["items"]
    total = 0
    for it in items:
        total += sum(1 for q in _reapply_film(Path(it["path"])) if q.get("jobId"))
    log.info("re-apply filters: %d job(s) queued across %d film(s)", total, len(items))
    return {"films": len(items), "jobs": total}


#: Sampled frames per minute of film, measured over 40 real shot lists
#: (35.9/min) — used before a film's shots have been detected.
_FRAMES_PER_MIN = 36


_frame_cache: dict[str, tuple[float, int, bool]] = {}


def _frame_estimate(media: Path) -> tuple[int, bool]:
    """Frames a visual pass would sample: exact from a saved shot list, else
    from the runtime. Cached per film so the page's polling stays instant;
    one ffprobe with a short timeout, never the retrying probe a render uses."""
    from .shots import load_shots, sample_times

    shots_file = media.with_name(media.stem + ".shots.json")
    try:
        stamp = shots_file.stat().st_mtime if shots_file.is_file() else 0.0
    except OSError:
        stamp = 0.0
    hit = _frame_cache.get(str(media))
    if hit and hit[0] == stamp:
        return hit[1], hit[2]
    frames, exact = 0, False
    if stamp:
        try:
            frames = sum(len(sample_times(s, 2.5, 2)) for s in load_shots(shots_file))
            exact = True
        except (OSError, ValueError):
            frames = 0
    if not frames:
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(media)],
                capture_output=True, text=True, timeout=10,
            ).stdout.strip()
            frames = int(float(out) / 60 * _FRAMES_PER_MIN)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            frames = 110 * _FRAMES_PER_MIN  # a typical feature
    _frame_cache[str(media)] = (stamp, frames, exact)
    return frames, exact


@app.get("/api/cloud")
def cloud_status(path: str) -> dict:
    """Everything the review page's Claude panel shows for one film: whether
    a key is set, what a pass would cost, what has been spent, and the
    film's Claude jobs (for live progress)."""
    from . import cloud
    from .engines.vlm_engine import CLAUDE_FRAME_WIDTH, VLMEngine, _observe_prompt
    from .guide import load_guide
    media = _film_or_404(path)
    stored = worker_settings.get_settings()

    frames, exact = _frame_estimate(media)
    system = VLMEngine._claude_system(_observe_prompt(), load_guide(media))
    prompt_tokens = int(len(system) / 3.6)  # ~3.6 chars/token for English
    timeline = timeline_for(media)
    pending = [
        s for s in (timeline.segments if timeline else [])
        if s.approved is None and s.engine != "manual" and not s.verification
    ]
    scenes = sum(1 for s in pending if VerifyEngine._is_visual(s))
    words = sum(1 for s in pending if not VerifyEngine._is_visual(s) and s.engine in ("whisper", "subtitles", "dialogue"))
    estimate = cloud.estimate_film(
        frames, prompt_tokens, CLAUDE_FRAME_WIDTH, round(CLAUDE_FRAME_WIDTH * 9 / 16),
        stored.claudeVisionModel, stored.claudeVerifyModel, scenes, words,
        runtime_min=frames / _FRAMES_PER_MIN,
    )
    estimate["dialogueReady"] = (
        media.with_name(media.stem + ".whisper.json").is_file()
        or any(media.parent.glob(media.stem + "*.srt"))
    )
    estimate["framesExact"] = exact

    film_jobs = [j for j in jobs.store.list_jobs() if j.mediaPath == str(media)]
    spent = round(sum(j.costUsd for j in film_jobs), 4)
    cloud_jobs = [
        {
            "id": j.id, "engine": j.engine, "status": j.status, "progress": j.progress,
            "options": {"reapply": bool(j.options.get("reapply")), "backend": j.options.get("backend")},
            "stage": j.stage, "error": (j.error or "").split("\n")[0] or None,
            "costUsd": j.costUsd, "createdAt": j.createdAt,
        }
        for j in film_jobs
        if j.engine in ("verify", "dialogue") or j.options.get("backend") == "claude"
    ][:6]
    return {
        "configured": cloud.configured(),
        "backend": stored.visionBackend,
        "visionModel": stored.claudeVisionModel,
        "verifyModel": stored.claudeVerifyModel,
        "maxUsdPerFilm": stored.claudeMaxUsdPerFilm,
        "estimate": estimate,
        "spentUsd": spent,
        "jobs": cloud_jobs,
    }


@app.get("/api/segments", response_model=Timeline)
def segments_for_media(path: str, approvedOnly: bool = True) -> Timeline:
    """Look up a reviewed timeline by media path.

    This is what the Jellyfin plugin calls: it knows a library item's file
    path but not our job ids. Results from every engine that has analyzed
    the file are merged, so one call returns skips, mutes and blurs
    together.
    """
    # A recent miss for this exact path? Answer 404 without the NAS round trip
    # `timeline_for` would otherwise cost (see _segments_neg_cache). Keyed by the
    # raw path so a repeated poll skips even resolve_media.
    now = time.monotonic()
    with _segments_neg_lock:
        cached = _segments_neg_cache.get(path)
        if cached is not None and now - cached < _SEGMENTS_NEG_TTL_S:
            raise HTTPException(404, f"no analysis found for {path}")

    def _remember_miss() -> None:
        with _segments_neg_lock:
            _segments_neg_cache[path] = now

    # Jellyfin sends its own mount path, which will not exist on this box.
    media = resolve_media(path)
    if media is None:
        _remember_miss()
        raise HTTPException(404, f"media not found: {path}")
    timeline = timeline_for(media)
    if timeline is None:
        _remember_miss()
        raise HTTPException(404, f"no analysis found for {media}")

    # Hit: drop any stale miss so a freshly analyzed film serves immediately.
    with _segments_neg_lock:
        _segments_neg_cache.pop(path, None)

    if approvedOnly:
        timeline.segments = [s for s in timeline.segments if s.approved is True]
    return timeline


#: Bound on how many paths a status batch resolves/reads at once. Each path
#: costs a couple of blocking filesystem calls (resolve, and — once a film is
#: analyzed — a sidecar read + clean-copy check), often over SMB/NAS at tens
#: of ms apiece; running them one at a time made a full-library batch take
#: as long as every film's I/O added up. They touch no shared mutable state
#: (the index/store below are already lock-protected for concurrent reads),
#: so a small thread pool hides that latency instead of paying it serially.
_STATUS_FAN_OUT = 16


@app.post("/api/status", response_model=list[MediaStatus])
def status_for_media(req: StatusRequest) -> list[MediaStatus]:
    """Review state for a page of the library, in one round trip.

    The Jellyfin review page lists items straight from Jellyfin, then asks
    here for the part only the worker knows: how many findings each film
    has, how many are still awaiting a decision, and whether analysis is
    queued or running.
    """
    paths = req.paths or []
    if not paths:
        return []

    # Match jobs by file name rather than fingerprint: fingerprinting reads
    # 24MB per film, which is far too slow for a whole page of a library. Keep
    # every job per name (newest first), not just one: a film can have several
    # engines queued/running at once, and a running pass hidden behind a queued
    # one of the same file read as "stuck".
    jobs_by_name: dict[str, list[Job]] = {}
    for job in store.list_jobs():  # newest first
        jobs_by_name.setdefault(Path(job.mediaPath).name.lower(), []).append(job)

    # Show a running/rendering pass before a queued one; both before anything
    # finished. Within a rank the newest wins (the list is already newest-first
    # and the sort is stable).
    active_rank = {JobStatus.running: 0, JobStatus.rendering: 1, JobStatus.queued: 2}

    def brief(job: Job) -> JobBrief:
        return JobBrief(
            id=job.id, status=job.status, progress=job.progress,
            stage=job.stage, error=job.error, engine=job.engine,
        )

    def status_for_one(path: str) -> MediaStatus:
        status = MediaStatus(path=path)
        media = resolve_media(path)
        if media is None:
            return status

        status.resolvedPath = str(media)
        film_jobs = jobs_by_name.get(media.name.lower(), [])

        active = sorted(
            (j for j in film_jobs if j.status in active_rank),
            key=lambda j: active_rank[j.status],
        )
        status.jobs = [brief(j) for j in active]
        # Headline: the top active job, else the newest job of any kind (so a
        # lone "failed" still surfaces).
        headline = active[0] if active else (film_jobs[0] if film_jobs else None)
        status.job = brief(headline) if headline else None

        # Analysis engines already finished for this film, so the UI can stop
        # offering to re-run one that is done. "render" is not an analysis
        # engine, so restrict to the registered detectors. Job rows are only
        # half the story — they can be cleared from the queue — so the sidecar
        # (which stamps each segment with the engine that produced it) is folded
        # in below, so a film analysed in an earlier session still reads "done".
        engines_done = {
            j.engine for j in film_jobs
            if j.status in (JobStatus.completed, JobStatus.rendered) and j.engine in ENGINES
        }

        # Reading the sidecar is a NAS round trip; skip it unless the cached
        # index says one exists, or a finished job means it was just written.
        # An unanalyzed library page then does zero per-film NAS I/O and stays
        # fast (the sequential per-film stat is what timed out the grid).
        just_analyzed = any(
            j.status in (JobStatus.completed, JobStatus.rendered) for j in film_jobs
        )
        if sidecar_exists(media) or just_analyzed:
            # A single malformed sidecar (hand-edited, or a write cut short)
            # must not 500 this whole batch — every other film in the page is
            # still reviewable, so report this one as errored and move on.
            try:
                timeline = timeline_for(media)
            except Exception as exc:
                log.exception("unreadable sidecar for %s", media)
                status.sidecarError = str(exc)
                timeline = None
            if timeline is not None:
                status.analyzed = True
                status.total = len(timeline.segments)
                status.approved = sum(1 for s in timeline.segments if s.approved is True)
                status.rejected = sum(1 for s in timeline.segments if s.approved is False)
                status.pending = status.total - status.approved - status.rejected
                engines_done |= {
                    s.engine for s in timeline.segments if s.engine in ENGINES
                }
                status.cleanCopy = _has_clean_copy(media, film_jobs)

        status.enginesDone = sorted(engines_done)
        return status

    with ThreadPoolExecutor(max_workers=min(_STATUS_FAN_OUT, len(paths))) as pool:
        # map() preserves input order even though workers finish out of order.
        return list(pool.map(status_for_one, paths))


@app.post("/api/reindex")
def reindex() -> dict:
    """Rebuild the media/sidecar index now, instead of waiting out its TTL.

    The review grid answers "analyzed?" from a cached walk of the media roots.
    A sidecar written after that walk — by the batch tool, or copied in by
    hand — is invisible until the cache expires, so the grid shows a reviewed
    film as "not analyzed". The batch pings this when it finishes, and the
    grid can offer it as a manual refresh.
    """
    warm_media_index()
    # A film analyzed since the last walk now has a sidecar; forget any cached
    # "no analysis" misses so /api/segments reflects it at once.
    with _segments_neg_lock:
        _segments_neg_cache.clear()
    return {"status": "ok"}


@app.post("/api/jobs/{job_id}/requeue", response_model=Job)
def requeue_job(job_id: str) -> Job:
    """Retry a failed or cancelled job from the back of the queue."""
    try:
        return jobs.requeue(job_id)
    except KeyError:
        raise HTTPException(404, f"job {job_id} not found")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/jobs/{job_id}/render", response_model=Job, status_code=202)
def render(job_id: str, req: RenderRequest | None = None) -> Job:
    try:
        return jobs.submit_render(job_id, req.outputPath if req else None)
    except KeyError:
        raise HTTPException(404, f"job {job_id} not found")
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@app.get("/api/render/plan")
def render_plan_for(path: str) -> dict:
    """Where a render of this film would write, and what it would replace.

    A clean copy is a file someone may be part-way through watching — and it is
    a perfectly ordinary thing to review and re-render, since a missed word is
    usually spotted while watching the clean version. So the caller is told both
    targets and picks: ``replace`` rewrites the copy this render supersedes,
    ``new`` writes the next free "Clean N" and leaves the old one playable.
    """
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    return render_plan(media)


@app.post("/api/render", response_model=Job, status_code=202)
def render_media(path: str, req: RenderRequest | None = None) -> Job:
    """Render a clean copy from a film's APPROVED findings, by media path.

    This is what the Jellyfin film view calls. Jellyfin knows a film by its
    own mount path, not our job ids, so — like /api/segments and /api/status —
    it addresses the film by path. Only approved findings are acted on: mutes
    and blurs, which Jellyfin cannot apply during playback, folded together
    with any approved skips into one clean copy. The original is never touched;
    the job it returns is polled via /api/jobs/{id} for progress.
    """
    media = resolve_media(path)
    if media is None:
        raise HTTPException(404, f"media not found: {path}")
    try:
        return jobs.submit_media_render(
            str(media),
            req.outputPath if req else None,
            mode=req.mode if req else "replace",
        )
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
