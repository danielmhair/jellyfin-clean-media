"""The optional Claude backends: frame pass, second-opinion pass, cost, settings.

No request leaves the machine here: ``cloud.ask_json`` (or the engine's
``_ask_claude``) is stubbed, the same way test_vlm_pool stubs Ollama.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import worker.settings as worker_settings
from worker import cloud
from worker.engines.verify_engine import VerifyEngine
from worker.engines.vlm_engine import CLAUDE_HOST, VLMEngine
from worker.main import app
from worker.models import Segment, Timeline
from worker.policy import OBSERVATIONS
from worker.review import load_timeline, merge_segments, save_timeline
from worker.shots import Shot, sample_times, save_shots


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_settings, "_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(worker_settings, "_current", None)
    # Requests are stubbed; a key only has to *exist* to pass the precheck.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")


def _film(tmp_path, n_shots=30):
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"not a real video")
    shots = [Shot(i, i * 24, (i + 1) * 24, float(i), float(i + 1)) for i in range(n_shots)]
    cache = tmp_path / "shots.json"
    save_shots(shots, cache)
    plan = sum(len(sample_times(s, 2.5, 1)) for s in shots)
    return media, cache, plan


def _obs(**flags):
    out = {k: False for k in OBSERVATIONS}
    out.update(flags)
    out["description"] = "a frame"
    out["guide_match"] = ""
    return out


class _Progress:
    def __init__(self):
        self.stages: list[str] = []
        self.cost = 0.0

    def __call__(self, frac, stage):
        if stage:
            self.stages.append(stage)

    def set_cost(self, usd):
        self.cost = usd


def _run(eng, media, cache, progress=None, **extra):
    opts = {"shots": str(cache), "minSamples": 1, "backend": "claude", **extra}
    return eng.analyze(media, "fp", opts, progress or _Progress())


# -- cost ------------------------------------------------------------------


def test_usage_cost_prices_every_token_kind():
    usage = SimpleNamespace(
        input_tokens=1_000_000, output_tokens=1_000_000,
        cache_creation_input_tokens=1_000_000, cache_read_input_tokens=1_000_000,
    )
    # Haiku 5.5: 0.10 + 0.50 + 0.125 + 0.01
    assert cloud.usage_cost(cloud.HAIKU, usage) == pytest.approx(0.735)
    # An unknown model is priced high, never as free.
    assert cloud.usage_cost("claude-new-model", usage) == cloud.usage_cost(cloud.OPUS, usage)


def test_estimate_scales_with_frames_and_flags():
    small = cloud.estimate_film(1000, 800, 768, 432, cloud.HAIKU, cloud.OPUS, 0, 0)
    big = cloud.estimate_film(4000, 800, 768, 432, cloud.HAIKU, cloud.OPUS, 20, 60)
    assert 0.05 < small["visionUsd"] < 0.25
    assert big["visionUsd"] > 3 * small["visionUsd"] - 0.01
    assert small["verifyUsd"] == 0 and big["verifyUsd"] > 0
    assert cloud.image_tokens(768, 432) == 28 * 16


# -- frame pass ------------------------------------------------------------


def test_claude_backend_runs_frames_in_parallel_and_reports_cost(tmp_path, monkeypatch):
    media, cache, plan = _film(tmp_path)
    eng = VLMEngine()
    monkeypatch.setattr(eng, "_grab", lambda m, when, width=512: b"jpeg")
    monkeypatch.setattr(eng, "_ask", lambda *a, **k: pytest.fail("Ollama must not be called"))
    live, peak, lock = [0], [0], threading.Lock()

    def fake(model, jpeg, system, meter):
        import time
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.01)
        meter.add(model, SimpleNamespace(input_tokens=450, output_tokens=100,
                                         cache_read_input_tokens=800,
                                         cache_creation_input_tokens=0))
        with lock:
            live[0] -= 1
        return _obs(female_topless=True)

    monkeypatch.setattr(eng, "_ask_claude", fake)
    progress = _Progress()
    timeline, _ = _run(eng, media, cache, progress, concurrency=4)

    assert peak[0] > 1  # genuinely concurrent requests
    assert timeline.segments and timeline.segments[0].category == "nudity"
    assert progress.cost > 0
    assert any("$" in s for s in progress.stages)  # live spend in the progress line


def test_a_declined_frame_is_flagged_for_a_person_not_dropped(tmp_path, monkeypatch):
    media, cache, _ = _film(tmp_path, n_shots=5)
    eng = VLMEngine()
    monkeypatch.setattr(eng, "_grab", lambda m, when, width=512: b"jpeg")
    calls = {"n": 0}

    def fake(model, jpeg, system, meter):
        calls["n"] += 1
        return {"_refused": True} if calls["n"] == 1 else _obs()

    monkeypatch.setattr(eng, "_ask_claude", fake)
    timeline, _ = _run(eng, media, cache, concurrency=1)
    assert [s.category for s in timeline.segments] == ["needs_review"]


def test_bad_key_stops_the_pass_at_once_with_the_reason(tmp_path, monkeypatch):
    media, cache, plan = _film(tmp_path)
    eng = VLMEngine()
    monkeypatch.setattr(eng, "_grab", lambda m, when, width=512: b"jpeg")
    calls = {"n": 0}

    def fake(*a):
        calls["n"] += 1
        raise cloud.CloudFatal("Claude rejected the API key: invalid x-api-key")

    monkeypatch.setattr(eng, "_ask_claude", fake)
    with pytest.raises(RuntimeError, match="API key"):
        _run(eng, media, cache, concurrency=2)
    assert calls["n"] < plan  # didn't grind through every frame first


def test_spending_cap_stops_and_keeps_progress(tmp_path, monkeypatch):
    media, cache, plan = _film(tmp_path)
    eng = VLMEngine()
    monkeypatch.setattr(eng, "_grab", lambda m, when, width=512: b"jpeg")

    def fake(model, jpeg, system, meter):
        meter.add(cloud.OPUS, SimpleNamespace(input_tokens=10_000, output_tokens=0))  # $0.04
        return _obs()

    monkeypatch.setattr(eng, "_ask_claude", fake)
    with pytest.raises(RuntimeError, match="limit"):
        _run(eng, media, cache, concurrency=1, maxUsd=0.1)
    checkpoint = media.with_name(media.stem + ".vlm-progress.json")
    assert checkpoint.exists()
    import json
    saved = json.loads(checkpoint.read_text())
    assert 0 < len(saved["done"]) < plan
    assert saved["costUsd"] >= 0.1  # a resume continues the film's real total


def test_guide_is_background_not_evidence():
    system = VLMEngine._claude_system("PROMPT", "A couple kiss in a bedroom at 1h10.")
    assert "A couple kiss" in system
    assert "not in this frame" in system
    assert "guide_match" in VLMEngine._claude_schema()["required"]


# -- second opinion ----------------------------------------------------------


def _sidecar(media, segments):
    save_timeline(media, Timeline(mediaFingerprint="fp", segments=segments, nextSegmentId=10))


def test_verify_checks_only_undecided_flags_and_never_decides(tmp_path, monkeypatch):
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    _sidecar(media, [
        Segment(id=1, startMs=0, endMs=4000, category="nudity", confidence=1, engine="vlm",
                reasoning="shot 3: woman undressing"),
        Segment(id=2, startMs=9000, endMs=9500, category="profanity", confidence=1,
                engine="whisper", reasoning="[hell] what the hell"),
        Segment(id=3, startMs=12000, endMs=12500, category="profanity", confidence=1,
                engine="subtitles", reasoning="[hell] heaven and hell", approved=True),
        Segment(id=4, startMs=20000, endMs=21000, category="manual", confidence=1,
                engine="manual", reasoning="added by hand"),
    ])
    eng = VerifyEngine()
    monkeypatch.setattr(eng, "_frames", lambda m, s: [b"a", b"b", b"c"])
    sent = []

    def fake_ask(model, system, content, schema, **kw):
        sent.append(schema)
        if "results" in schema["properties"]:
            return {"results": [{"id": 2, "verdict": "confirmed", "note": "profane exclamation"}]}
        return {"verdict": "rejected", "category": "none", "note": "she is wearing a dress"}

    monkeypatch.setattr(cloud, "ask_json", fake_ask)
    progress = _Progress()
    eng.analyze(media, "fp", {}, progress)

    after = {s.id: s for s in load_timeline(media).segments}
    assert after[1].verification["verdict"] == "rejected"
    assert after[2].verification["verdict"] == "confirmed"
    assert after[3].verification is None  # already decided: not sent
    assert after[4].verification is None  # manual: not sent
    assert after[1].approved is None and after[2].approved is None  # advice only
    assert len(sent) == 2
    assert "1 confirmed" in progress.stages[-1] and "1 rejected" in progress.stages[-1]


def test_verify_skips_already_checked_unless_asked(tmp_path, monkeypatch):
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    _sidecar(media, [Segment(id=1, startMs=0, endMs=4000, category="nudity", confidence=1,
                             engine="vlm", verification={"verdict": "confirmed"})])
    eng = VerifyEngine()
    monkeypatch.setattr(cloud, "ask_json", lambda *a, **k: pytest.fail("should not call"))
    progress = _Progress()
    eng.analyze(media, "fp", {}, progress)
    assert "nothing to check" in progress.stages[-1]


def test_verify_is_never_deduplicated():
    assert VerifyEngine.reuse_results is False


# -- decisions survive a re-run ---------------------------------------------------


def test_rerun_keeps_word_decisions_without_engine_ref():
    prior = [Segment(id=5, startMs=1000, endMs=1400, category="profanity", confidence=1,
                     engine="whisper", approved=True, recommendedAction="mute")]
    fresh = [Segment(id=1, startMs=1080, endMs=1420, category="profanity", confidence=1,
                     engine="whisper", recommendedAction="mute")]
    out = merge_segments(prior, fresh, {"whisper"}, floor=6)
    assert len(out) == 1 and out[0].approved is True


def test_rerun_does_not_reuse_one_decision_for_two_findings():
    prior = [Segment(id=5, startMs=1000, endMs=1400, category="profanity", confidence=1,
                     engine="whisper", approved=False)]
    fresh = [
        Segment(id=1, startMs=1000, endMs=1400, category="profanity", confidence=1, engine="whisper"),
        Segment(id=2, startMs=1500, endMs=1900, category="profanity", confidence=1, engine="whisper"),
    ]
    out = merge_segments(prior, fresh, {"whisper"})
    assert [s.approved for s in out] == [False, None]


# -- settings -------------------------------------------------------------------


def test_api_key_is_write_only_and_kept_on_unrelated_saves():
    client = TestClient(app)
    body = client.get("/api/settings").json()
    body["settings"]["anthropicApiKey"] = "sk-ant-test-123"
    body["settings"]["visionBackend"] = "claude"
    saved = client.put("/api/settings", json=body["settings"]).json()
    assert saved["settings"]["anthropicApiKey"] == ""  # never echoed
    assert saved["anthropicKeySet"] is True
    assert worker_settings.get_settings().anthropicApiKey == "sk-ant-test-123"

    # Saving other settings from a page that never saw the key keeps it.
    saved["settings"]["flagUnderwear"] = False
    again = client.put("/api/settings", json=saved["settings"]).json()
    assert again["anthropicKeySet"] is True

    again["settings"]["anthropicApiKey"] = worker_settings.CLEAR_KEY
    cleared = client.put("/api/settings", json=again["settings"]).json()
    assert cleared["anthropicKeySet"] is False


def test_unknown_backend_falls_back_to_local():
    s = worker_settings.WorkerSettings(visionBackend="gpt")
    assert worker_settings.set_settings(s).visionBackend == "local"


def test_claude_jobs_get_their_own_lane():
    from worker.models import Job
    from worker.queue import JobQueue

    def job(engine, **opts):
        return Job(id="x", mediaPath="m", engine=engine, options=opts)

    assert JobQueue._lane_for(job("vlm", backend="claude")) == "cloud"
    assert JobQueue._lane_for(job("verify")) == "cloud"
    assert JobQueue._lane_for(job("vlm", backend="local")) == "vlm"
    assert JobQueue._lane_for(job("whisper")) == "general"
    assert CLAUDE_HOST == "claude"


def test_no_key_fails_up_front_in_plain_words(tmp_path, monkeypatch):
    from worker.engines.dialogue_engine import DialogueEngine

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    monkeypatch.setattr(cloud, "ask_json", lambda *a, **k: pytest.fail("must not send"))
    for eng in (DialogueEngine(), VerifyEngine()):
        with pytest.raises(cloud.CloudFatal, match="no Claude API key"):
            eng.analyze(media, "fp", {}, _Progress())
    media_cache = tmp_path / "shots.json"
    save_shots([Shot(0, 0, 24, 0.0, 1.0)], media_cache)
    with pytest.raises(RuntimeError, match="no Claude API key"):
        VLMEngine().analyze(media, "fp", {"shots": str(media_cache), "backend": "claude"}, _Progress())


def test_queued_visual_pass_takes_the_default_backend(tmp_path, monkeypatch):
    """Regression: submit chose the backend, then rebuilt the options from the
    request and dropped it — every visual pass queued from the library ran
    locally even with Claude selected."""
    from worker.models import JobCreate
    from worker.queue import JobQueue
    from worker.store import Store

    worker_settings.set_settings(worker_settings.WorkerSettings(visionBackend="claude"))
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    q = JobQueue(Store(db_path=tmp_path / "jobs.db"), allowed_fn=lambda now: False, poll_s=0.01)
    q.set_paused(True)
    for force in (False, True):
        job = q.submit(JobCreate(mediaPath=str(media), engine="vlm", force=force))
        assert job.options["backend"] == "claude"
        assert JobQueue._lane_for(job) == "cloud"
    local = q.submit(JobCreate(mediaPath=str(media), engine="vlm", options={"backend": "local"}))
    assert local.options["backend"] == "local"


def test_spending_limit_holds_instead_of_retrying(monkeypatch):
    """A monthly spending limit arrives as a 429; it must pause the Claude
    work (like no credit), not be retried as a passing rate limit."""
    import anthropic
    import httpx2

    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    resp = httpx2.Response(429, request=req, json={"error": {"type": "rate_limit_error",
                           "message": "You have reached your specified API usage limits."}})
    err = anthropic.EnforcedSpendLimitReachedError("You have reached your specified API usage limits.",
                                                   response=resp, body=None)

    class FakeMessages:
        def create(self, **kw):
            raise err

    monkeypatch.setattr(cloud, "client", lambda: SimpleNamespace(messages=FakeMessages()))
    with pytest.raises(cloud.CloudNoCredit, match="spending limit"):
        cloud.ask_json(cloud.HAIKU, "sys", [{"type": "text", "text": "x"}], {"type": "object"})


@pytest.mark.parametrize("message, held", [
    ("You have reached your specified API usage limits. You will regain access on 2027-01-01 at 00:00 UTC.", True),
    ("output_config.format.schema: invalid schema", False),
])
def test_spending_limit_sent_as_a_400_holds(monkeypatch, message, held):
    """Regression: the organization's monthly limit really arrives as a 400
    invalid_request_error. It was taken for a malformed request, so queued
    Claude jobs failed one after another instead of pausing. The visual pass
    wraps the error, and the queue must still recognise it."""
    import anthropic
    import httpx2
    from worker.queue import _no_credit

    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    resp = httpx2.Response(400, request=req, json={"error": {"type": "invalid_request_error",
                           "message": message}})

    class FakeMessages:
        def create(self, **kw):
            raise anthropic.BadRequestError(f"400 {message}", response=resp, body=None)

    monkeypatch.setattr(cloud, "client", lambda: SimpleNamespace(messages=FakeMessages()))
    with pytest.raises(RuntimeError) as caught:
        try:
            cloud.ask_json(cloud.HAIKU, "sys", [{"type": "text", "text": "x"}], {"type": "object"})
        except cloud.CloudFatal as fatal:
            raise RuntimeError(f"stopped: {fatal} (progress saved)") from fatal
    assert _no_credit(caught.value) is held


def _reply(stop_reason, *texts):
    return SimpleNamespace(
        stop_reason=stop_reason, model=cloud.OPUS,
        usage=SimpleNamespace(input_tokens=10, output_tokens=10),
        content=[SimpleNamespace(type="thinking", thinking="")]
        + [SimpleNamespace(type="text", text=t) for t in texts],
    )


def _fake_beta(monkeypatch, reply):
    sent = {}

    def create(**kw):
        sent.update(kw)
        return reply

    fake = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setattr(cloud, "client", lambda: fake)
    return sent


def test_thinking_models_get_room_to_think_and_the_last_text_is_read(monkeypatch):
    sent = _fake_beta(monkeypatch, _reply("end_turn", '{"a": fal', '{"a": true}'))
    out = cloud.ask_json(cloud.OPUS, "sys", [{"type": "text", "text": "x"}], {"type": "object"}, max_tokens=400)
    assert out == {"a": True}
    assert sent["max_tokens"] == 400 + cloud.THINKING_ROOM


def test_an_answer_that_missed_the_schema_is_retried_not_read(monkeypatch):
    _fake_beta(monkeypatch, _reply("schema_enforcement_failed", '{"a": true}'))
    with pytest.raises(cloud.CloudTransient):
        cloud.ask_json(cloud.OPUS, "sys", [{"type": "text", "text": "x"}], {"type": "object"})


def test_every_selectable_model_has_a_price():
    assert set(cloud.VISION_MODELS) | set(cloud.VERIFY_MODELS) <= set(cloud.PRICES)
