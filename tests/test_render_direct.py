"""Renders read the film and write the copy straight over the network.

Staging through local disk (robocopy down, render, robocopy up) made a render
spend most of its time copying. It stays only as a fallback, for when the
direct attempt actually fails.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest

import worker.queue as queue_mod
from worker.models import Job, JobStatus, Segment, Timeline
from worker.queue import JobCancelled, JobQueue
from worker.review import save_timeline
from worker.store import Store


@pytest.fixture
def setup(tmp_path, monkeypatch):
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    save_timeline(media, Timeline(mediaFingerprint="fp", segments=[
        Segment(id=1, startMs=1000, endMs=2000, category="profanity", confidence=1,
                engine="whisper", recommendedAction="mute", approved=True),
    ]))
    q = JobQueue(Store(db_path=tmp_path / "jobs.db"), allowed_fn=lambda now: False, poll_s=0.01)
    q.set_paused(True)
    job = Job(id="r1", mediaPath=str(media), engine="render", status=JobStatus.rendering,
              options={"renderOutputPath": str(tmp_path / "Some Film (2010) - Clean.mkv")})
    q.store.save_job(job)

    staged: list[Path] = []

    @contextlib.contextmanager
    def fake_local_media(path, progress=None):
        staged.append(path)
        yield path

    monkeypatch.setattr(queue_mod, "local_media", fake_local_media)
    # Pretend the film lives on the share, so the fallback is allowed.
    monkeypatch.setattr(queue_mod, "_on_share", lambda p: True)
    return q, job, staged


def test_render_reads_and_writes_directly(setup, monkeypatch):
    q, job, staged = setup
    calls = []

    def fake_render(src, timeline, output, cb, duration_s=None, stage_output=True):
        calls.append(stage_output)
        return output

    monkeypatch.setattr(queue_mod, "render_clean", fake_render)
    monkeypatch.setattr(queue_mod, "write_origin_record", lambda *a, **k: None)
    q._render_media(job)
    assert calls == [False]  # one direct render, output not staged
    assert staged == []      # the film was never copied down


def test_a_failed_direct_render_retries_once_via_local_copies(setup, monkeypatch):
    q, job, staged = setup
    calls = []

    def fake_render(src, timeline, output, cb, duration_s=None, stage_output=True):
        calls.append(stage_output)
        if not stage_output:
            raise RuntimeError("ffmpeg render failed: Input/output error")
        return output

    monkeypatch.setattr(queue_mod, "render_clean", fake_render)
    monkeypatch.setattr(queue_mod, "write_origin_record", lambda *a, **k: None)
    q._render_media(job)
    assert calls == [False, True]
    assert len(staged) == 1


def test_a_cancel_is_never_retried(setup, monkeypatch):
    q, job, staged = setup

    def fake_render(*a, **k):
        raise JobCancelled()

    monkeypatch.setattr(queue_mod, "render_clean", fake_render)
    with pytest.raises(JobCancelled):
        q._render_media(job)
    assert staged == []


def test_a_rendering_job_can_be_cancelled(setup):
    q, job, staged = setup
    assert q.cancel("r1") is True
    assert q.store.get_job("r1").status == JobStatus.cancelled
