"""The full filter list: categories from observations, per-category findings,
re-apply without a new scan, the credit hold, and per-film pass ordering."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import worker.settings as worker_settings
from worker import cloud
from worker import filters as F
from worker.engines.vlm_engine import VLMEngine, enabled_visual
from worker.models import Job, JobCreate, JobStatus
from worker.queue import JobQueue, _no_credit
from worker.shots import Shot, save_shots
from worker.store import Store


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_settings, "_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(worker_settings, "_current", None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")


# -- observations -> categories ------------------------------------------------


@pytest.mark.parametrize("obs,expected", [
    ({"violence_action": True}, {"violence"}),
    ({"violence_action": True, "blood_visible": True}, {"violence_graphic"}),
    ({"gore": True, "blood_visible": True}, {"gore", "violence_graphic"}),
    ({"dead_body": True}, {"disturbing"}),
    ({"female_topless": True, "underwear_only": True}, {"nudity"}),  # not also "immodesty"
    ({"revealing_clothing": True}, {"immodesty"}),
    ({"kissing": True, "kissing_sexual": True}, {"intense_kissing"}),
    ({"alcohol": True, "smoking": True}, {"alcohol", "smoking"}),
    ({"male_shirtless": True}, {"shirtless"}),
    ({}, set()),
])
def test_observations_map_to_categories(obs, expected):
    assert F.visual_categories(obs) == expected


def test_every_category_has_a_filter_and_every_observation_is_asked():
    produced = set()
    for key in F.VISUAL_OBSERVATIONS:
        produced |= F.visual_categories({key: True})
    assert produced <= F.VISUAL_IDS
    assert set(F.DIALOGUE_KINDS.values()) <= set(F.BY_ID)


def test_defaults_and_legacy_toggles():
    on = enabled_visual(worker_settings.WorkerSettings())
    assert {"nudity", "violence_graphic", "gore", "immodesty"} <= on
    assert "violence" not in on and "shirtless" not in on
    legacy = enabled_visual(worker_settings.WorkerSettings(flagMaleShirtless=True, flagUnderwear=False))
    assert "shirtless" in legacy and "immodesty" not in legacy
    explicit = enabled_visual(worker_settings.WorkerSettings(flagUnderwear=False, filters={"immodesty": True}))
    assert "immodesty" in explicit  # the newer per-filter setting wins


# -- frame pass: one finding per category, re-apply for free -------------------


def _film(tmp_path, n=6):
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    shots = [Shot(i, i * 24, (i + 1) * 24, float(i), float(i + 1)) for i in range(n)]
    cache = tmp_path / "shots.json"
    save_shots(shots, cache)
    return media, cache


def _verdict(**flags):
    out = {k: False for k in F.VISUAL_OBSERVATIONS}
    out.update(flags)
    out.update(description="a frame", guide_match="")
    return out


def test_a_frame_with_several_problems_is_several_findings_and_reapply_is_free(tmp_path, monkeypatch):
    media, cache = _film(tmp_path)
    eng = VLMEngine()
    monkeypatch.setattr(eng, "_grab", lambda m, when, width=512: b"jpeg")

    def fake(model, jpeg, system, meter):
        return _verdict(violence_action=True, alcohol=True)

    monkeypatch.setattr(eng, "_ask_claude", fake)
    opts = {"shots": str(cache), "minSamples": 1, "backend": "claude", "concurrency": 2}
    tl, _ = eng.analyze(media, "fp", opts, lambda f, s: None)
    assert {s.category for s in tl.segments} == set()  # violence & alcohol are off by default

    # Tick them on and re-apply: same frames, nothing sent. Violence's
    # question was asked (graphic violence, on by default, needs it), so it
    # re-applies; alcohol's wasn't (nothing ticked needed it), so it can't —
    # the price of asking only what's ticked.
    worker_settings.set_settings(worker_settings.WorkerSettings(filters={"violence": True, "alcohol": True}))
    monkeypatch.setattr(eng, "_ask_claude", lambda *a: pytest.fail("re-apply must not scan"))
    tl, _ = eng.analyze(media, "fp", {**opts, "reapply": True}, lambda f, s: None)
    assert sorted({s.category for s in tl.segments}) == ["violence"]
    assert all(s.engineRef.startswith(s.category + ":") for s in tl.segments)


def test_reapply_without_a_scan_says_so(tmp_path):
    media, cache = _film(tmp_path)
    with pytest.raises(RuntimeError, match="run a scan first"):
        VLMEngine().analyze(media, "fp", {"shots": str(cache), "backend": "claude", "reapply": True},
                            lambda f, s: None)


def test_old_checkpoints_carry_their_flagged_frames(tmp_path, monkeypatch):
    """A checkpoint from before every frame was kept (only 'hits') re-applies."""
    from worker.engines import vlm_engine

    media, cache = _film(tmp_path, n=2)
    eng = VLMEngine()
    prompt = vlm_engine._observe_prompt()
    plan_keys = [f"{i}:{t:.2f}" for i in range(2) for t in [i + 0.5]]
    media.with_name(media.stem + ".vlm-progress.json").write_text(json.dumps({
        "model": vlm_engine.DEFAULT_MODEL, "prompt": vlm_engine._prompt_digest(prompt),
        "hits": {"1": {"category": "nudity", "description": "old", "at": 1.5,
                       "observations": {"female_topless": True}}},
        "done": plan_keys,
    }))
    monkeypatch.setattr(eng, "_ask", lambda *a, **k: pytest.fail("no scan"))
    tl, _ = eng.analyze(media, "fp", {"shots": str(cache), "minSamples": 1, "host": "http://x:1",
                                      "reapply": True}, lambda f, s: None)
    assert [s.category for s in tl.segments] == ["nudity"]


# -- queue: credit hold and per-film ordering -----------------------------------


def _queue(tmp_path):
    q = JobQueue(Store(db_path=tmp_path / "jobs.db"), allowed_fn=lambda now: True, poll_s=0.01)
    q.set_paused(True)
    return q


def test_no_credit_is_recognised_through_the_engine_wrapper():
    try:
        try:
            raise cloud.CloudNoCredit("Claude account has no credit left")
        except cloud.CloudFatal as exc:
            raise RuntimeError(f"stopped: {exc}") from exc
    except RuntimeError as wrapped:
        assert _no_credit(wrapped)
    assert not _no_credit(RuntimeError("ffmpeg failed"))


def test_a_check_waits_for_its_films_other_passes(tmp_path):
    q = _queue(tmp_path)
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    scan = q.submit(JobCreate(mediaPath=str(media), engine="vlm", options={"backend": "claude"}))
    check = q.submit(JobCreate(mediaPath=str(media), engine="verify"))
    q._paused = False
    picked = q._select_runnable("cloud")
    assert picked.id == scan.id  # the check can't go first
    s = q.store.get_job(scan.id)
    s.status = JobStatus.completed
    q.store.save_job(s)
    assert q._select_runnable("cloud").id == check.id
    q._paused = True


def test_credit_hold_stops_claude_jobs_until_resume(tmp_path):
    q = _queue(tmp_path)
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    q.submit(JobCreate(mediaPath=str(media), engine="vlm", options={"backend": "claude"}))
    q._paused = False
    q._cloud_hold = "credit"
    assert q._select_runnable("cloud") is None
    q.set_paused(False)  # "Resume" after topping up
    assert q.cloud_hold() is None
    assert q._select_runnable("cloud") is not None
    q.set_paused(True)


def test_reapply_reads_a_local_scan_even_when_claude_is_the_default(tmp_path, monkeypatch):
    """Regression: films scanned locally (before the backend option existed)
    failed to re-apply once Claude became the default backend."""
    from worker.engines import vlm_engine

    worker_settings.set_settings(worker_settings.WorkerSettings(visionBackend="claude"))
    media, cache = _film(tmp_path, n=2)
    media.with_name(media.stem + ".vlm-progress.json").write_text(json.dumps({
        "model": vlm_engine.DEFAULT_MODEL, "prompt": "an-older-prompt",
        "observed": {"1:1.50": {"o": ["female_topless"], "d": "old"}},
        "done": ["0:0.50", "1:1.50"],
    }))
    eng = VLMEngine()
    monkeypatch.setattr(eng, "_ask", lambda *a, **k: pytest.fail("no scan"))
    tl, _ = eng.analyze(media, "fp", {"shots": str(cache), "minSamples": 1, "backend": "local",
                                      "host": "http://x:1", "reapply": True}, lambda f, s: None)
    assert [s.category for s in tl.segments] == ["nudity"]


def test_reapply_job_keeps_the_films_scan_backend(tmp_path, monkeypatch):
    import worker.main as main

    worker_settings.set_settings(worker_settings.WorkerSettings(visionBackend="claude"))
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    store = Store(db_path=tmp_path / "jobs.db")
    q = JobQueue(store, allowed_fn=lambda now: True, poll_s=0.01)
    q.set_paused(True)
    store.save_job(Job(id="old", mediaPath=str(media), engine="vlm", status=JobStatus.completed, options={}))
    monkeypatch.setattr(main, "jobs", q)
    queued = main._reapply_film(media)
    job = store.get_job(queued[0]["jobId"])
    assert job.options["backend"] == "local" and job.options["reapply"] is True


def test_a_whole_film_single_shot_is_recognised_as_broken():
    from worker.shots import shots_look_wrong, time_windows

    assert shots_look_wrong([Shot(0, 0, 250000, 0.0, 10500.0)])
    real = [Shot(i, 0, 0, i * 4.0, (i + 1) * 4.0) for i in range(2500)]
    assert not shots_look_wrong(real)
    assert not shots_look_wrong([Shot(0, 0, 100, 0.0, 300.0)])  # a 5-minute clip may be one shot
    windows = time_windows(20.0, 6.0)
    assert [round(w.start_s) for w in windows] == [0, 6, 12, 18] and windows[-1].end_s == 20.0


def test_frames_are_placed_into_shots_by_time(tmp_path):
    """Observations saved against an old (broken) shot list still land in
    the right shots of a rebuilt list."""
    shots = {i: Shot(i, 0, 0, i * 10.0, (i + 1) * 10.0) for i in range(30)}
    observed = {  # all saved as "shot 0" by a broken one-shot list
        "0:15.00": {"o": ["blood_visible"], "d": "a"},
        "0:250.00": {"o": ["blood_visible"], "d": "b"},
    }
    enabled = frozenset({"violence_graphic"})
    segs = VLMEngine()._segments_from_observed(observed, shots, enabled, {"padShots": 0})
    assert [(s.startMs, s.endMs) for s in segs] == [(10000, 20000), (250000, 260000)]


def test_only_the_ticked_categories_are_asked_about():
    focused = {"shirtless", "intense_kissing", "nudity", "nudity_implied", "sexual_activity",
               "sex_implied", "sexual_assault", "suggestive", "gore"}
    keys = F.observations_for(focused)
    assert set(keys) == {"male_shirtless", "kissing_sexual", "female_topless", "buttocks_or_genitals",
                         "implied_nudity", "sex_act", "sex_implied", "sexual_assault",
                         "sexualised_framing", "gore"}
    assert "blood_visible" not in keys and "drugs" not in keys and "alcohol" not in keys
    schema = VLMEngine._claude_schema(keys)
    assert set(schema["required"]) == set(keys) | {"description", "guide_match"}
    from worker.engines.vlm_engine import _observe_prompt_full
    prompt = _observe_prompt_full(keys)
    assert '"gore"' in prompt and '"alcohol"' not in prompt
    # Every filter's needs are real observations.
    for needs in F.OBSERVATIONS_FOR.values():
        assert set(needs) <= set(F.VISUAL_OBSERVATIONS)
    assert set(F.OBSERVATIONS_FOR) == set(F.VISUAL_IDS)
