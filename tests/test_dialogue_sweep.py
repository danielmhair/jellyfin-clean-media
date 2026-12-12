"""The whole-dialogue sweep: Claude reads every line for words the list missed.

``cloud.ask_json`` is stubbed — no request leaves the machine.
"""

from __future__ import annotations

import json

import pytest

import worker.settings as worker_settings
from worker import cloud
from worker.engines.dialogue_engine import DialogueEngine
from worker.models import Segment, Timeline
from worker.review import save_timeline


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_settings, "_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(worker_settings, "_current", None)
    # Requests are stubbed; a key only has to *exist* to pass the precheck.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")


def _film(tmp_path):
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    transcript = {
        "segments": [
            {"start": 10.0, "end": 12.0, "text": " What the hell is this?",
             "words": [{"word": " What", "start": 10.0, "end": 10.2},
                       {"word": " the", "start": 10.2, "end": 10.3},
                       {"word": " hell", "start": 10.3, "end": 10.6},
                       {"word": " is", "start": 10.6, "end": 10.7},
                       {"word": " this?", "start": 10.7, "end": 11.0}]},
            {"start": 20.0, "end": 21.5, "text": " Oh my gosh.",
             "words": [{"word": " Oh", "start": 20.0, "end": 20.2},
                       {"word": " my", "start": 20.2, "end": 20.4},
                       {"word": " gosh.", "start": 20.4, "end": 20.9}]},
        ]
    }
    media.with_name(media.stem + ".whisper.json").write_text(json.dumps(transcript))
    media.with_name(media.stem + ".eng.srt").write_text(
        "1\n00:00:10,000 --> 00:00:12,000\nWhat the hell is this?\n\n"
        "2\n00:00:20,000 --> 00:00:21,500\nOh my God.\n\n"
        "3\n00:00:30,000 --> 00:00:31,000\nScrew you, jackhole.\n"
    )
    return media


class _P:
    def __init__(self):
        self.stages = []

    def __call__(self, frac, stage):
        if stage:
            self.stages.append(stage)


def test_sweep_adds_only_missed_words_timed_to_the_spoken_word(tmp_path, monkeypatch):
    media = _film(tmp_path)
    # "hell" was already caught by the word list.
    save_timeline(media, Timeline(mediaFingerprint="fp", segments=[
        Segment(id=1, startMs=10150, endMs=10750, category="profanity", confidence=1,
                engine="whisper", reasoning="[hell] What the hell is this?"),
    ]))
    worker_settings.set_settings(worker_settings.WorkerSettings(profanityIncludeBlasphemy=True))
    sent = []

    def fake(model, system, content, schema, **kw):
        sent.append((system, content[0]["text"]))
        return {"found": [
            {"line": "A1", "word": "hell", "speech_word": "hell", "kind": "profanity", "note": "exclamation"},
            {"line": "S2", "word": "God", "speech_word": "gosh", "kind": "blasphemy", "note": "speech softened it to gosh"},
            {"line": "S3", "word": "jackhole", "speech_word": "", "kind": "profanity", "note": "minced insult"},
            {"line": "S99", "word": "ghost", "speech_word": "", "kind": "profanity", "note": "invented line"},
        ]}

    monkeypatch.setattr(cloud, "ask_json", fake)
    timeline, _ = DialogueEngine().analyze(media, "fp", {}, _P())

    words = [s.reasoning.split("]")[0].lstrip("[") for s in timeline.segments]
    assert words == ["God", "jackhole"]  # hell skipped (already flagged), S99 ignored
    god = timeline.segments[0]
    # Timed to the transcript's "gosh" — the word actually spoken there.
    assert 20200 <= god.startMs <= 20400 and god.endMs <= 21100
    assert god.approved is None and god.recommendedAction == "mute"
    assert "blasphemy" in god.reasoning and "timing: word" in god.reasoning
    jack = timeline.segments[1]
    assert "timing: line" not in jack.reasoning or jack.confidence == 0.5  # no speech: flagged as rough
    # Both transcripts went out, each line with its id.
    assert "S2 [SUBTITLES" in sent[0][1] and "A2 [SPEECH" in sent[0][1]
    assert "God, Jesus" in sent[0][0]  # blasphemy on in settings → asked for


def test_every_category_is_read_and_the_ticks_decide(tmp_path, monkeypatch):
    """The read always asks for everything; a filter that is off just doesn't
    become a finding — and re-applying later needs no new read."""
    media = _film(tmp_path)
    systems = []
    found = [
        {"line": "S2", "word": "God", "speech_word": "gosh", "kind": "blasphemy", "note": "exclamation"},
        {"line": "S3", "word": "screw you", "speech_word": "", "kind": "profanity", "note": "insult"},
    ]
    monkeypatch.setattr(cloud, "ask_json", lambda m, system, *a, **k: systems.append(system) or {"found": found})
    tl, _ = DialogueEngine().analyze(media, "fp", {}, _P())  # blasphemy off by default
    assert "blasphemy:" in systems[0] and "implied_sex" in systems[0]
    assert [s.category for s in tl.segments] == ["profanity"]

    # Tick blasphemy on, re-apply: from the saved read, no new request.
    worker_settings.set_settings(worker_settings.WorkerSettings(filters={"blasphemy": True}))
    monkeypatch.setattr(cloud, "ask_json", lambda *a, **k: pytest.fail("re-apply must not read again"))
    tl, _ = DialogueEngine().analyze(media, "fp", {"reapply": True}, _P())
    assert sorted(s.category for s in tl.segments) == ["blasphemy", "profanity"]


def test_reapply_without_a_saved_read_says_so(tmp_path):
    media = _film(tmp_path)
    with pytest.raises(RuntimeError, match="Find missed words"):
        DialogueEngine().analyze(media, "fp", {"reapply": True}, _P())


def test_word_list_findings_get_their_own_category():
    from worker.engines.profanity import word_category

    assert word_category("God") == "blasphemy"
    assert word_category("stupid") == "crude_language"
    assert word_category("damn") == "profanity"


def test_sweep_needs_a_transcript(tmp_path):
    media = tmp_path / "Some Film (2010).mkv"
    media.write_bytes(b"x")
    with pytest.raises(RuntimeError, match="profanity pass"):
        DialogueEngine().analyze(media, "fp", {}, _P())


@pytest.mark.parametrize("a,b,same", [
    ("fuck", "fucking", True),
    ("damnit", "dammit", True),
    ("ass", "assume", False),
    ("hell", "hell", True),
    ("god", "gosh", False),
])
def test_word_matching(a, b, same):
    assert DialogueEngine._close(a, b) is same


def test_sweep_runs_in_the_cloud_lane_and_is_never_deduplicated():
    from worker.models import Job
    from worker.queue import JobQueue

    assert JobQueue._lane_for(Job(id="x", mediaPath="m", engine="dialogue")) == "cloud"
    assert DialogueEngine.reuse_results is False
