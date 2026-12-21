"""Job queue: three lanes run concurrently, each single-file within itself.

The ``vlm`` lane claims queued visual-analysis jobs (one at a time — a VLM job
already fans its own samples out across every configured Ollama host, see
``vlm_engine.py``, so the lane itself never needs more than one slot). The
``general`` lane claims whisper/subtitle/pureframe analysis, one at a time.
The ``render`` lane claims every render (a ``rendering`` job), also one at a
time. Splitting these into three lanes is what lets a whisper pass, a visual
pass and a render run at once; within a lane, order and one-at-a-time
semantics are unchanged from before lanes existed.

A render earns its own lane rather than sharing ``general``: it is
ffmpeg/CPU-bound (a mute-only render never touches the GPU at all; a blur or
skip render uses the NVENC hardware encoder, a different unit from the CUDA
compute whisper and the VLM use), so it is never fighting either analysis
pass for the same resource, and there is no reason to make a rendered-and-
ready film wait behind an hours-long transcription pass.

That said, a whisper job loads its own CUDA model on this same worker
machine, so it is only genuinely a different resource from the visual pass
when the visual pass isn't currently using this machine's own GPU (a remote
pool host, e.g. a second machine's Ollama, doesn't count). The general lane
holds a queued whisper job back while ``vlm_engine.local_host_busy()`` says
this machine's GPU is in active use for a running visual pass, so the
machine already helping that pass keeps helping it rather than defecting to
a lower-priority whisper job — see ``_select_runnable``.
"""

from __future__ import annotations

import math
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import schedule as schedule_mod
from .cleancopy import (
    clean_output_path,
    next_clean_output_path,
    render_source,
    render_target,
    write_origin_record,
)
from .engines import ENGINES, vlm_engine
from .logging_config import get_logger
from .models import Job, JobCreate, JobStatus, Timeline
from .render import approved_for_render, render as render_clean
from .staging import local_media
from .store import Store, media_fingerprint

log = get_logger("queue")


#: A pass waits while any of these is still queued or running for the same
#: film: the missed-word sweep reads both transcripts, and the double-check
#: checks what every other pass found.
_DEPENDS_ON: dict[str, tuple[str, ...]] = {
    "dialogue": ("subtitles", "whisper"),
    "verify": ("subtitles", "whisper", "vlm", "dialogue"),
}


def _no_credit(exc: BaseException) -> bool:
    """Whether an engine failure was Claude reporting the credit is used up."""
    from .cloud import CloudNoCredit

    seen = 0
    while exc is not None and seen < 10:
        if isinstance(exc, CloudNoCredit):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def _on_share(path: Path) -> bool:
    """A UNC path (\\\\server\\share\\...): the network share renders fall back
    to staging for."""
    return str(path).startswith("\\\\")


def _name(job: Job) -> str:
    """Just the file name, for readable log lines (paths are long)."""
    return Path(job.mediaPath).name


def _fmt_duration(seconds: float) -> str:
    """A compact human duration, e.g. '4.2s', '3m12s', '1h04m'."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    whole = int(seconds)
    if whole < 3600:
        return f"{whole // 60}m{whole % 60:02d}s"
    return f"{whole // 3600}h{(whole % 3600) // 60:02d}m"


class JobCancelled(Exception):
    """Raised inside a running job to abort it when a cancel is requested."""


class JobPaused(Exception):
    """Raised inside a resumable job when the schedule window closes mid-run.

    The job is re-queued rather than failed; it resumes from its engine's
    checkpoint when the allowed window reopens.
    """


class JobQueue:
    def __init__(
        self,
        store: Store,
        *,
        allowed_fn: Optional[Callable[[datetime], bool]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        poll_s: float = 30.0,
    ):
        self.store = store
        # The queue order lives on the jobs themselves (``queuePosition``), not
        # in an in-memory FIFO, so it can be reordered and survives a restart.
        # Two lane threads (see _loop/_lane_for) each wait on this condition
        # and, when woken (a submit, reorder, requeue, resume, or the poll_s
        # timeout), run the lowest-position runnable job in their own lane.
        # ``_paused`` holds the *start* of the next job in either lane — it
        # never preempts one already running. ``_running_ids`` holds those, so
        # they're excluded from the "waiting" count and from the other lane's
        # selection.
        self._cond = threading.Condition()
        self._paused = False
        #: Set when Claude reports the credit is used up: Claude jobs stay
        #: queued (not failed) until the admin resumes the queue.
        self._cloud_hold: Optional[str] = None
        # One id per active lane (at most one "vlm" + one "general" + one
        # "render" job at a time). Every job in this set is already committed
        # to a lane and must not be claimed again by another lane's loop.
        self._running_ids: set[str] = set()
        # Ids asked to stop. A queued job is skipped when its turn comes; a
        # running job aborts at its next progress tick (see _progress_cb).
        self._cancelled: set[str] = set()
        self._cancel_lock = threading.Lock()
        # Schedule gating (injectable for tests). ``allowed_fn`` answers "may
        # analysis run at this moment?"; the queue holds analysis jobs outside
        # the window and pauses a resumable pass when the window closes.
        self._allowed_fn = allowed_fn or schedule_mod.is_allowed
        # Aware UTC so the schedule can convert into its own timezone; a naive
        # injected now_fn (tests) is still honoured as local wall-clock.
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._sleep_fn = sleep_fn or time.sleep
        self._poll_s = poll_s
        # Re-enqueue anything a previous run left unfinished BEFORE the worker
        # starts, so it resumes in the original order rather than losing the
        # in-memory queue on restart.
        self._recover()
        self._workers = [
            threading.Thread(target=self._loop, args=(lane,), daemon=True, name=f"job-worker-{lane}")
            for lane in ("vlm", "general", "render", "cloud")
        ]
        for w in self._workers:
            w.start()

    # -- crash/restart recovery ----------------------------------------------

    @staticmethod
    def _kind_for(job: Job) -> Optional[str]:
        """The queue 'kind' to reprocess a persisted job with, or None if done.

        Mirrors how the submit_* methods classify work: a queued/running job is
        an analysis pass; a rendering job is a sidecar render (engine=="render")
        or an engine-plan render (any other engine, via ``submit_render``).
        """
        if job.status in (JobStatus.queued, JobStatus.running):
            return "analyze"
        if job.status == JobStatus.rendering:
            return "render_media" if job.engine == "render" else "render"
        return None

    def _recover(self) -> None:
        """Ready jobs left unfinished by a previous run, in submission order.

        The processing order lives on the jobs (``queuePosition``); the worker
        selects the lowest-position runnable job straight from the store, so a
        restart doesn't lose the queue. What recovery must still do is reset the
        status of anything caught mid-flight and give any job that predates
        ``queuePosition`` a position derived from ``createdAt`` — so the order
        the administrator submitted (and reordered) is preserved across the
        restart. A pass interrupted mid-run reads as ``running``/``rendering``;
        it is reset so the UI shows it waiting and the worker re-runs it.
        Resumable analysis engines (the VLM) then resume from their on-disk
        checkpoint; others re-run from the start. Terminal jobs are untouched.
        """
        pending = [
            j for j in self.store.list_jobs()
            if j.status in (JobStatus.queued, JobStatus.running, JobStatus.rendering)
        ]
        pending.sort(key=lambda j: j.createdAt)  # oldest first == original order

        next_pos = self._alloc_position()
        recovered = 0
        for job in pending:
            if self._kind_for(job) is None:
                continue
            changed = False
            if job.status == JobStatus.running:
                # Interrupted analysis: back to queued so _analyze re-runs it.
                # Progress is kept so a resumable engine shows where it resumes.
                job.status = JobStatus.queued
                job.stage = "resuming after restart"
                changed = True
            elif job.status == JobStatus.rendering:
                job.stage = "resuming render after restart"
                changed = True
            if job.queuePosition is None:
                # Predates queuePosition: assign one in createdAt order so it
                # sorts after any already-positioned job but keeps its relative
                # place among the other unpositioned ones.
                job.queuePosition = next_pos
                next_pos += 1
                changed = True
            if changed:
                self.store.save_job(job)
            recovered += 1

        if recovered:
            log.info(
                "recovery: readied %d unfinished job(s) from the store, "
                "resuming in submission order", recovered,
            )

    # -- persisted-order selection -------------------------------------------

    def _alloc_position(self) -> int:
        """The next end-of-queue position: above every position now in the store."""
        positions = [
            j.queuePosition for j in self.store.list_jobs()
            if j.queuePosition is not None
        ]
        return (max(positions) + 1) if positions else 0

    @staticmethod
    def _order_key(job: Job) -> tuple:
        """Sort key: by position (unset last), then submission time."""
        pos = job.queuePosition if job.queuePosition is not None else math.inf
        return (pos, job.createdAt)

    @staticmethod
    def _lane_for(job: Job) -> str:
        """Which lane claims this job: ``"vlm"``, ``"render"`` or ``"general"``.

        A *queued* vlm-engine job is GPU-inference-bound in the way that needs
        its own lane. A ``rendering`` job — regardless of which engine
        produced the analysis it renders from — is ffmpeg/CPU-bound (or
        NVENC-bound for a blur/skip render), a different resource from either
        analysis pass, so it gets its own lane too rather than queuing behind
        an hours-long transcription. Everything else (whisper/subtitle/
        pureframe analysis) shares the general lane, one at a time, exactly as
        the single worker loop behaved before lanes existed.
        """
        if job.status == JobStatus.queued and (
            job.engine in ("verify", "dialogue")
            or (job.engine == "vlm" and job.options.get("backend") == "claude")
        ):
            # Claude passes use no local GPU and finish in minutes: they get
            # their own lane so they never wait behind a day-long local pass.
            return "cloud"
        if job.status == JobStatus.queued and job.engine == "vlm":
            return "vlm"
        if job.status == JobStatus.rendering:
            return "render"
        return "general"

    def _select_runnable(self, lane: str) -> Optional[Job]:
        """The lowest-position job in ``lane`` that may start right now, or None.

        Runnable means: a render (``rendering`` — never schedule-gated) or an
        analysis job (``queued``) while the schedule window is open. Selection
        is schedule-aware so an analysis job blocked by the window is simply not
        picked yet — the worker never *commits* to a job while it waits, which is
        what lets a reorder made during the wait take effect. Nothing is picked
        while the queue is paused (but a job already running is not preempted).
        """
        if self._paused:
            return None
        if lane == "cloud" and self._cloud_hold:
            return None
        allowed = self._analysis_allowed()
        best: Optional[Job] = None
        best_key: Optional[tuple] = None
        all_jobs = self.store.list_jobs()
        # What is still to come for each film, so a pass waits for the passes
        # whose results it reads, whichever lane those run in.
        pending_for: dict[str, set[str]] = {}
        for j in all_jobs:
            if j.status in (JobStatus.queued, JobStatus.running) and j.id not in self._cancelled:
                pending_for.setdefault(j.mediaPath, set()).add(j.engine)
        for job in all_jobs:
            if job.id in self._running_ids:
                continue  # already claimed by the other lane
            if job.status == JobStatus.rendering:
                pass  # renders are never gated by the schedule
            elif job.status == JobStatus.queued:
                # The analysis-hours window protects this machine's GPU/CPU;
                # a cloud pass barely touches either, so it isn't held.
                if not allowed and self._lane_for(job) != "cloud":
                    continue
            else:
                continue
            if self._lane_for(job) != lane:
                continue
            if job.id in self._cancelled:
                continue  # cancelled mid-flight, status not yet reflected
            if job.status == JobStatus.queued:
                waits_on = _DEPENDS_ON.get(job.engine, ())
                others = pending_for.get(job.mediaPath, set())
                if any(dep in others for dep in waits_on if dep != job.engine):
                    continue  # e.g. a double-check waiting for its film's scan
            if (
                job.status == JobStatus.queued
                and job.engine == "whisper"
                and vlm_engine.local_host_busy()
            ):
                # Whisper loads its own CUDA model on this same machine, so
                # starting it while a visual pass is actively using this
                # machine's own GPU (as opposed to only a remote pool host)
                # would fight Ollama for the one card instead of genuinely
                # running in parallel. Leave it queued; a render or another
                # general-lane job that doesn't touch the local GPU is still
                # free to go ahead of it.
                continue
            key = self._order_key(job)
            if best_key is None or key < best_key:
                best, best_key = job, key
        return best

    def _claim_next(self, lane: str) -> Job:
        """Block until a runnable job exists in ``lane``, then mark and return it.

        Woken by ``_cond`` on any queue change, and every ``poll_s`` regardless,
        so a schedule window opening or a paused flag clearing is re-evaluated
        without an explicit signal.
        """
        while True:
            with self._cond:
                job = self._select_runnable(lane)
                if job is not None:
                    self._running_ids.add(job.id)
                    return job
                if lane == "cloud":
                    # Nothing time-based holds a cloud job (no schedule, no
                    # GPU): every reason it could become runnable notifies
                    # _cond, so the timeout is only a safety net.
                    self._cond.wait(timeout=max(self._poll_s, 5.0))
                    continue
                self._announce_schedule_hold()
                if lane == "general":
                    self._announce_gpu_hold()
                self._cond.wait(timeout=self._poll_s)

    def _announce_schedule_hold(self) -> None:
        """Mark queued analysis jobs as waiting when the window is what holds them.

        Selection is schedule-aware, so a held analysis job is never claimed and
        the old ``_await_schedule`` no longer runs to set its stage. Restore that
        signal here: while the window is shut (and the queue isn't paused), any
        queued job's stage reads "waiting for scheduled hours". Written only on
        the transition, so it is not a per-poll write.
        """
        if self._paused or self._analysis_allowed():
            return
        for job in self.store.list_jobs():
            if (
                job.status == JobStatus.queued
                and job.id not in self._cancelled
                and job.stage != "waiting for scheduled hours"
                and self._lane_for(job) != "cloud"  # cloud jobs aren't held
            ):
                job.stage = "waiting for scheduled hours"
                self.store.save_job(job)
                log.info(
                    "job %s waiting for scheduled hours (%s on %s)",
                    job.id, job.engine, _name(job),
                )

    def _announce_gpu_hold(self) -> None:
        """Mark queued whisper jobs as waiting when this machine's own GPU is why.

        Mirrors ``_announce_schedule_hold``: only called once the general
        lane has nothing else runnable, so a whisper job blocked by
        ``vlm_engine.local_host_busy()`` (see ``_select_runnable``) still
        tells the administrator why it hasn't started, instead of just
        sitting at "queued". Written only on the transition.
        """
        if self._paused or not vlm_engine.local_host_busy():
            return
        hold_stage = "waiting for the visual pass to free this machine's GPU"
        for job in self.store.list_jobs():
            if (
                job.status == JobStatus.queued
                and job.engine == "whisper"
                and job.id not in self._cancelled
                and job.stage != hold_stage
            ):
                job.stage = hold_stage
                self.store.save_job(job)
                log.info(
                    "job %s waiting for this machine's GPU to free up (whisper on %s)",
                    job.id, _name(job),
                )

    def _signal(self) -> None:
        """Wake the worker to re-evaluate what to run (after any queue change)."""
        with self._cond:
            self._cond.notify_all()

    def _analysis_allowed(self) -> bool:
        return bool(self._allowed_fn(self._now_fn()))

    def submit(self, req: JobCreate) -> Job:
        media = Path(req.mediaPath)
        if not media.is_file():
            raise FileNotFoundError(f"media not found: {media}")
        if req.engine not in ENGINES:
            raise ValueError(f"unknown engine '{req.engine}'; installed: {list(ENGINES)}")

        fingerprint = media_fingerprint(media)
        # An unforced submit of an unchanged file is treated as an accidental
        # duplicate (a batch script re-run, a double click) and gets the old
        # result back rather than burning GPU time on identical work. An
        # admin explicitly asking to re-run a "Done" pass means the opposite
        # — they want fresh findings — so force=True skips this reuse.
        options = dict(req.options)
        if req.engine == "vlm" and not options.get("backend"):
            # Fix the backend at submit time, so the job's lane, its label in
            # the queue and what it actually runs all agree even if the
            # default changes while it waits.
            from .settings import get_settings

            options["backend"] = get_settings().visionBackend or "local"
        duplicate = (
            None if req.force or options.get("reapply")
            or not getattr(ENGINES[req.engine], "reuse_results", True)
            else self.store.find_completed_by_fingerprint(fingerprint, req.engine)
        )
        if duplicate and duplicate.options.get("backend", "local") != options.get(
            "backend", "local"
        ):
            # A finished local pass is not the Claude pass being asked for
            # (or vice versa): different model, different findings.
            duplicate = None
        if duplicate:
            log.info(
                "job %s: reusing completed %s result for %s (no re-analysis)",
                duplicate.id, req.engine, media.name,
            )
            return duplicate

        # (``options`` was built above, with the backend fixed in; rebuilding
        # it from req.options here silently dropped that choice, sending every
        # library-queued visual pass to the local model.)
        if req.force:
            # Skipping the reuse shortcut above only stops the queue from
            # handing back the same completed job — each engine keeps its own
            # on-disk cache below that (whisper's transcript sidecar, the
            # VLM's .vlm-progress.json checkpoint), which would otherwise
            # still load old work and finish in a fraction of a second
            # instead of genuinely re-analysing. force has to reach both.
            options.setdefault("forceTranscribe", True)
            options.setdefault("restart", True)

        job = Job(
            id=uuid.uuid4().hex[:12],
            mediaPath=str(media),
            engine=req.engine,
            mediaFingerprint=fingerprint,
            options=options,
        )
        with self._cond:
            job.queuePosition = self._alloc_position()
            self.store.save_job(job)
            self._cond.notify_all()
        log.info(
            "job %s queued: %s on %s (queue depth %d)",
            job.id, req.engine, media.name, self.queue_size(),
        )
        return job

    def submit_render(self, job_id: str, output_path: Optional[str]) -> Job:
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(job_id)
        if job.status not in (JobStatus.completed, JobStatus.rendered):
            raise ValueError(f"job {job_id} is not completed (status={job.status.value})")
        if output_path:
            job.options["renderOutputPath"] = output_path
        job.status = JobStatus.rendering
        job.progress = 0.0
        job.stage = "queued for rendering"
        with self._cond:
            job.queuePosition = self._alloc_position()
            self.store.save_job(job)
            self._cond.notify_all()
        return job

    def submit_media_render(
        self,
        media_path: str,
        output_path: Optional[str] = None,
        mode: str = "replace",
    ) -> Job:
        """Render a clean copy from a film's APPROVED sidecar findings, by path.

        Unlike ``submit_render`` — which renders one analysis job's own stored
        timeline through that engine's renderer — this reads the film's
        ``.cleanmedia.json`` sidecar, the source of truth for review decisions,
        and folds every approved skip/mute/blur into one clean copy via the
        combined renderer. It is what the Jellyfin film view calls: it knows a
        film by path, not by job id, and only approved findings are acted on.

        ``mode`` picks between the two targets :func:`render_plan` offers —
        ``"replace"`` rewrites the clean copy this render supersedes,
        ``"new"`` writes the next free ``Clean N`` and leaves the old copy
        playable. An explicit ``output_path`` overrides both.
        """
        from .review import load_timeline

        asked = Path(media_path)
        if not asked.is_file():
            raise FileNotFoundError(f"media not found: {asked}")
        # The target is worked out from the file the caller named — asking to
        # render "Clean 2" and choosing "overwrite" has to mean that copy, not
        # the film's first one.
        target = Path(output_path) if output_path else render_target(asked, mode)
        # The *input* is always the film. A clean copy renders from what it was
        # made from, never from itself: the film plus today's approvals is the
        # whole answer, so a re-render picks up every finding rather than
        # stacking one edit on another, and it encodes the original once
        # instead of re-encoding an encode.
        media = render_source(asked)
        timeline = load_timeline(media)
        if timeline is None:
            raise ValueError(f"no analysis found for {media.name}; analyze it first")
        if not approved_for_render(timeline):
            raise ValueError(
                f"{media.name}: none of {len(timeline.segments)} finding(s) are "
                "approved — review and approve findings before rendering"
            )

        job = Job(
            id=uuid.uuid4().hex[:12],
            mediaPath=str(media),
            engine="render",  # a render-only job, not an analysis engine
            mediaFingerprint=timeline.mediaFingerprint,
            status=JobStatus.rendering,
            stage="queued for rendering",
        )
        # Resolved now, not at run time, so the caller can say where the copy is
        # going while the administrator is still looking at the dialog. A "new"
        # target is re-checked when the job runs, in case another render claimed
        # that number from the queue in the meantime.
        job.options["renderMode"] = mode
        job.options["renderOutputPath"] = str(target)
        with self._cond:
            job.queuePosition = self._alloc_position()
            self.store.save_job(job)
            self._cond.notify_all()
        return job

    def queue_size(self) -> int:
        """How many jobs are waiting to start (queued/rendering, not a running one)."""
        with self._cond:
            running = set(self._running_ids)
        n = 0
        for job in self.store.list_jobs():
            if (
                job.status in (JobStatus.queued, JobStatus.rendering)
                and job.id not in running
                and job.id not in self._cancelled
            ):
                n += 1
        return n

    # -- reorder / requeue / pause -------------------------------------------

    def reorder(self, ids: list[str]) -> list[Job]:
        """Reassign queue positions from a front-first list of job ids.

        Only jobs currently queued/rendering are repositioned (0..n in the given
        order); running, terminal and unknown ids are ignored, so a running pass
        is never preempted. Returns the full job list so the caller re-renders
        from the stored truth rather than its own optimistic order.
        """
        with self._cond:
            pending = {
                j.id: j for j in self.store.list_jobs()
                if j.status in (JobStatus.queued, JobStatus.rendering)
            }
            pos = 0
            for job_id in ids:
                job = pending.get(job_id)
                if job is None:
                    continue
                job.queuePosition = pos
                pos += 1
                self.store.save_job(job)
            self._cond.notify_all()
        return self.store.list_jobs()

    def requeue(self, job_id: str) -> Job:
        """Retry a failed or cancelled job from the back of the queue.

        Its progress, error and stage are cleared and it gets a fresh
        end-of-queue position (then it can be dragged to the front). Analysis
        jobs return to ``queued``; a render job returns to ``rendering`` so it is
        re-run as a render, not re-analyzed. Raises ``KeyError`` for an unknown
        id and ``ValueError`` for a job that is not failed/cancelled.
        """
        with self._cond:
            job = self.store.get_job(job_id)
            if job is None:
                raise KeyError(job_id)
            if job.status not in (JobStatus.failed, JobStatus.cancelled):
                raise ValueError(
                    f"job {job_id} is {job.status.value}, not a failed or "
                    "cancelled job that can be requeued"
                )
            is_render = job.engine == "render"
            job.status = JobStatus.rendering if is_render else JobStatus.queued
            job.progress = 0.0
            job.error = None
            job.stage = "queued for rendering" if is_render else "queued"
            job.queuePosition = self._alloc_position()
            self.store.save_job(job)
            with self._cancel_lock:
                self._cancelled.discard(job_id)
            self._cond.notify_all()
        return job

    def set_paused(self, paused: bool) -> bool:
        """Hold (or release) the start of the next job. Never preempts a running one.

        Resuming also lifts a hold placed because Claude ran out of credit:
        "Resume" after topping up is the one action that restarts it all.
        """
        with self._cond:
            self._paused = bool(paused)
            if not paused:
                self._cloud_hold = None
            self._cond.notify_all()
        return self._paused

    def cloud_hold(self) -> Optional[str]:
        return self._cloud_hold

    def is_paused(self) -> bool:
        return self._paused

    # -- cancellation ---------------------------------------------------------

    def cancel(self, job_id: str) -> bool:
        """Cancel a queued, running or rendering job. True if it was still active.

        A queued job is marked cancelled and skipped when the worker reaches it;
        a running job is flagged so its next progress tick raises and unwinds.
        A render unwinds the same way: its progress ticks come from ffmpeg (and
        the copy, when it falls back to staging), and both processes are killed
        on the way out, leaving no partial file behind.
        The record is left as ``cancelled`` rather than deleted, so a running
        pass cannot resurrect it by saving progress after the row is gone.
        """
        job = self.store.get_job(job_id)
        if not job or job.status not in (
            JobStatus.queued, JobStatus.running, JobStatus.rendering
        ):
            return False
        with self._cancel_lock:
            self._cancelled.add(job_id)
        job.status = JobStatus.cancelled
        job.stage = "cancelled"
        self.store.save_job(job)
        self._signal()  # re-evaluate: a cancelled queued job must not be picked
        return True

    def cancel_all(self) -> int:
        """Cancel every queued or running job. Returns how many were cancelled."""
        count = 0
        for job in self.store.list_jobs():
            if job.status in (JobStatus.queued, JobStatus.running) and self.cancel(job.id):
                count += 1
        return count

    def _is_cancelled(self, job_id: str) -> bool:
        with self._cancel_lock:
            return job_id in self._cancelled

    # -- worker thread --------------------------------------------------------

    def _loop(self, lane: str) -> None:
        # Nothing may end a lane's thread: an exception escaping here (a
        # locked or briefly unreadable job DB, a row that no longer
        # validates) would silently stop that lane for good while /api/health
        # still says ok and its jobs sit "queued" forever.
        while True:
            try:
                self._loop_once(lane)
            except Exception:  # noqa: BLE001
                log.exception("queue lane %s hit an error; carrying on", lane)
                self._sleep_fn(max(self._poll_s, 1.0))

    def _loop_once(self, lane: str) -> None:
        job = self._claim_next(lane)  # blocks until a runnable job is available
        job_id = job.id
        kind = self._kind_for(job)
        if kind is None or job.status == JobStatus.cancelled:
            # Raced to a terminal/cancelled state between select and claim.
            with self._cond:
                self._running_ids.discard(job_id)
            with self._cancel_lock:
                self._cancelled.discard(job_id)
            return
        try:
            if kind == "analyze":
                self._analyze(job)
            elif kind == "render_media":
                self._render_media(job)
            else:
                self._render(job)
        except JobPaused:
            # The schedule window closed mid-run: re-queue to resume from the
            # engine's checkpoint when it reopens, rather than fail or lose
            # the work done so far. Its position is kept, so it holds its
            # place in line and resumes first when the window reopens.
            job = self.store.get_job(job_id) or job
            job.status = JobStatus.queued
            job.stage = "paused — outside scheduled hours"
            self.store.save_job(job)
            log.info(
                "job %s paused at %.0f%% (outside scheduled hours) - will resume",
                job_id, (job.progress or 0.0) * 100,
            )
        except JobCancelled:
            # Requested stop, not a failure: record it as cancelled.
            job = self.store.get_job(job_id) or job
            job.status = JobStatus.cancelled
            job.stage = "cancelled"
            self.store.save_job(job)
            log.info("job %s cancelled (%s on %s)", job_id, job.engine, _name(job))
        except Exception as exc:  # noqa: BLE001 — job errors must not kill the worker
            if _no_credit(exc):
                # Out of Claude credit: hold, don't fail. The job keeps its
                # place (a frame scan also keeps its saved progress), and every
                # other Claude job waits behind it until Resume.
                job = self.store.get_job(job_id) or job
                job.status = JobStatus.queued
                job.stage = "paused — Claude credit or spending limit reached; add credit or wait for the limit to reset, then Resume"
                self.store.save_job(job)
                with self._cond:
                    self._cloud_hold = "credit"
                log.warning("job %s held: Claude credit/spending limit reached; Claude jobs paused until Resume", job_id)
                return
            job = self.store.get_job(job_id) or job
            job.status = JobStatus.failed
            job.error = f"{exc}\n{traceback.format_exc(limit=3)}"
            self.store.save_job(job)
            log.error(
                "job %s FAILED (%s on %s): %s",
                job_id, job.engine, _name(job), exc, exc_info=True,
            )
        finally:
            with self._cond:
                self._running_ids.discard(job_id)
                # Wake at once so the next job starts without waiting out a
                # full poll_s — matters for the FIFO-fast test cadence.
                self._cond.notify_all()
            with self._cancel_lock:
                self._cancelled.discard(job_id)

    def _progress_cb(self, job: Job, resumable: bool = False):
        # Progress fires many times a second; log only when a new 10% decile is
        # crossed or the stage text changes, so the log tracks the pass without
        # drowning in ticks. Held in a dict so the closure can mutate it.
        marks = {"decile": -1, "stage": None}

        def cb(fraction, stage):
            # Check first: cancel() has already written status=cancelled, and
            # saving progress here would clobber it back to running.
            if self._is_cancelled(job.id):
                raise JobCancelled()
            # A resumable pass yields here if the schedule window has closed, so
            # it re-queues and resumes later instead of running out of hours.
            if resumable and not self._analysis_allowed():
                raise JobPaused()
            advanced_decile = False
            if fraction is not None:
                job.progress = round(float(fraction), 4)
                decile = int(job.progress * 10)
                if decile > marks["decile"]:
                    marks["decile"] = decile
                    advanced_decile = True
            stage_changed = bool(stage) and stage != marks["stage"]
            if stage:
                marks["stage"] = stage
                job.stage = stage
            # One DEBUG line per pass step: a new 10% decile (with the current
            # stage), or a stage change on its own if progress didn't advance.
            if advanced_decile:
                log.debug(
                    "job %s: %3d%% - %s", job.id,
                    int(job.progress * 100), stage or job.stage or "",
                )
            elif stage_changed:
                log.debug("job %s: %s", job.id, stage)
            self.store.save_job(job)

        def set_cost(usd: float) -> None:
            """Record a cloud pass's spend; saved with the next tick."""
            job.costUsd = round(float(usd), 4)

        cb.set_cost = set_cost  # type: ignore[attr-defined]
        return cb

    def _await_schedule(self, job: Job) -> None:
        """Block until analysis is allowed by the schedule.

        Applies to every analysis job before it starts, so nothing kicks off
        outside the window. Raises :class:`JobCancelled` if the job is cancelled
        while waiting. A no-op when the schedule is unrestricted.
        """
        announced = False
        while not self._analysis_allowed():
            if self._is_cancelled(job.id):
                raise JobCancelled()
            if not announced:
                job.status = JobStatus.queued
                job.stage = "waiting for scheduled hours"
                self.store.save_job(job)
                announced = True
                log.info(
                    "job %s waiting for scheduled hours (%s on %s)",
                    job.id, job.engine, _name(job),
                )
            self._sleep_fn(self._poll_s)

    def _analyze(self, job: Job) -> None:
        engine = ENGINES[job.engine]
        cloud_lane = self._lane_for(job) == "cloud"
        # Hold before starting so a pass never begins outside the window; a
        # resumable pass can also pause mid-run (see _progress_cb). Cloud
        # passes are exempt (see _select_runnable).
        if not cloud_lane:
            self._await_schedule(job)

        job.status = JobStatus.running
        job.stage = "analyzing"
        self.store.save_job(job)
        started = time.monotonic()
        log.info("job %s started: %s on %s", job.id, job.engine, _name(job))

        timeline, plan_path = engine.analyze(
            Path(job.mediaPath),
            job.mediaFingerprint or "",
            job.options,
            self._progress_cb(
                job, resumable=getattr(engine, "resumable", False) and not cloud_lane
            ),
        )
        self.store.save_timeline(job.id, timeline)

        job = self.store.get_job(job.id) or job
        job.enginePlanPath = str(plan_path) if plan_path else None
        job.status = JobStatus.completed
        job.progress = 1.0
        job.stage = f"found {len(timeline.segments)} segment(s)"
        self.store.save_job(job)
        log.info(
            "job %s completed: %s on %s - %d finding(s) in %s",
            job.id, job.engine, _name(job), len(timeline.segments),
            _fmt_duration(time.monotonic() - started),
        )

    def _render(self, job: Job) -> None:
        engine = ENGINES[job.engine]
        timeline = self.store.get_timeline(job.id)
        if not timeline or not job.enginePlanPath:
            raise RuntimeError("no analysis results to render from")
        # Act only on what an administrator approved. Decisions live in the
        # film's sidecar (the review UI never writes the job DB), and the
        # renderers treat "not rejected" as "do it" — so without this, every
        # undecided detection from this engine would be cut or muted.
        from .review import load_timeline

        reviewed = load_timeline(Path(job.mediaPath))
        approved = [
            s for s in (reviewed.segments if reviewed else [])
            if s.engine == job.engine and s.approved is True
        ]
        if not approved:
            raise RuntimeError("nothing approved from this pass yet — approve findings in review first")
        timeline = timeline.model_copy(update={"segments": approved})

        media = Path(job.mediaPath)
        output = Path(job.options.get("renderOutputPath") or clean_output_path(media))
        started = time.monotonic()
        log.info("job %s rendering: %s (%s) -> %s", job.id, media.name, job.engine, output)

        rendered = engine.render(
            media, Path(job.enginePlanPath), timeline, output, self._progress_cb(job)
        )

        job = self.store.get_job(job.id) or job
        job.renderedPath = str(rendered)
        job.status = JobStatus.rendered
        job.progress = 1.0
        job.stage = "rendered clean copy"
        self.store.save_job(job)
        log.info(
            "job %s rendered clean copy in %s -> %s",
            job.id, _fmt_duration(time.monotonic() - started), rendered,
        )

    def _render_media(self, job: Job) -> None:
        """Render a clean copy straight from the sidecar's approved findings.

        The counterpart to ``submit_media_render``: no engine plan, no stored
        job timeline — just the reviewed sidecar and the combined renderer, so
        exactly what an administrator approved is what gets acted on.
        """
        from .review import load_timeline
        from .shots import media_duration

        media = Path(job.mediaPath)
        timeline = load_timeline(media)
        approved = approved_for_render(timeline) if timeline else []
        if not approved:
            # The sidecar changed (findings un-approved or deleted) between
            # submit and now — better to fail than render an empty diff.
            raise RuntimeError("no approved findings to render")

        output = Path(job.options.get("renderOutputPath") or clean_output_path(media))
        if job.options.get("renderMode") == "new" and output.exists():
            # "Keep the old copy" was chosen, but that number was taken between
            # queueing and now (a second render, or a hand-copied file). Move to
            # the next free one rather than overwriting the copy we promised to
            # spare.
            output = next_clean_output_path(media)
        started = time.monotonic()
        log.info(
            "job %s rendering: %s -> %s (%d approved finding(s))",
            job.id, media.name, output, len(approved),
        )

        # Skips shorten the film, so the renderer needs its true length to work
        # out the spans to keep. Mute/blur-only renders don't, so skip the probe.
        needs_duration = any(s.recommendedAction == "skip" for s in approved)

        assert timeline is not None  # approved is non-empty, so it loaded
        cb = self._progress_cb(job)
        reviewed = Timeline(mediaFingerprint=timeline.mediaFingerprint, segments=approved)

        def run(src: Path, stage: bool) -> Path:
            duration = media_duration(src) if needs_duration else None
            return render_clean(src, reviewed, output, cb, duration_s=duration, stage_output=stage)

        # Read the film and write the copy straight over the network. Staging
        # both through local disk (a full robocopy down, then up) made a
        # render spend most of its time copying — ~70 min just to stage a
        # 3.8 GB film on the share. The share used to drop long reads, so
        # that stays as a fallback: one retry the old way, only when the
        # direct attempt actually fails. A cancel/pause is never retried, and
        # a failed direct attempt leaves no file behind (it writes a
        # .cm-partial and swaps it in only when complete).
        try:
            rendered = run(media, stage=False)
        except (JobCancelled, JobPaused):
            raise
        except Exception as exc:  # noqa: BLE001
            if not (_on_share(media) or _on_share(output)):
                raise
            reason = str(exc).strip().splitlines()[0][:120] if str(exc).strip() else type(exc).__name__
            log.warning("job %s: direct render failed (%s); retrying via local copies", job.id, reason)
            cb(0.0, f"reading from the NAS failed ({reason}); retrying from a local copy")
            # The sidecar/origin record stay keyed to the original media path;
            # only the read is local.
            with local_media(media, cb) as decode_path:
                rendered = run(decode_path, stage=True)

        # Leave a trail from the copy back to the film and the cuts applied, so
        # a moment flagged while watching the copy can be placed in the film.
        write_origin_record(
            rendered,
            media,
            [(s.startMs, s.endMs) for s in approved if s.recommendedAction == "skip"],
        )

        job = self.store.get_job(job.id) or job
        job.renderedPath = str(rendered)
        job.status = JobStatus.rendered
        job.progress = 1.0
        job.stage = "rendered clean copy"
        self.store.save_job(job)
        log.info(
            "job %s rendered clean copy in %s -> %s",
            job.id, _fmt_duration(time.monotonic() - started), rendered,
        )
