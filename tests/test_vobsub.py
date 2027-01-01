from pathlib import Path

import pytest

from worker import retry
from worker.engines import subtitle_engine, vobsub
from worker.engines.subtitles import (
    Cue,
    check_read_complete,
    external_srt,
    is_commentary_track,
    parse_srt,
    repair_mojibake,
    write_srt,
)
from worker.engines.vobsub import _clean

# Written as escapes, not literals, so no editor or tool can silently
# normalise the very bytes under test.
CURLY = "beyond God’s boundaries"
MOJIBAKE = "beyond Godâ€™s boundaries"


def test_ocr_cleanup_fixes_common_confusions():
    assert _clean("|'m not going") == "I'm not going"
    # zero misread for the letter o, but only between letters
    assert _clean("s0me  text\nhere") == "some text here"
    assert _clean("- Get out!") == "Get out!"


def test_forced_track_is_not_selected(monkeypatch):
    """Discs carry several English tracks; only one holds the dialogue."""
    from worker.engines import vobsub

    monkeypatch.setattr(
        vobsub,
        "subtitle_packet_counts",
        lambda _p: {
            5: {"codec": "dvd_subtitle", "packets": 12, "language": "eng"},
            6: {"codec": "dvd_subtitle", "packets": 1333, "language": "eng"},
            7: {"codec": "dvd_subtitle", "packets": 996, "language": "spa"},
            10: {"codec": "dvd_subtitle", "packets": 12, "language": "eng"},
        },
    )
    assert vobsub.find_image_subtitle_stream(Path("x.mkv"), "eng") == 6


def test_signage_only_disc_returns_none(monkeypatch):
    from worker.engines import vobsub

    monkeypatch.setattr(
        vobsub,
        "subtitle_packet_counts",
        lambda _p: {5: {"codec": "dvd_subtitle", "packets": 12, "language": "eng"}},
    )
    assert vobsub.find_image_subtitle_stream(Path("x.mkv"), "eng") is None


def test_mojibake_from_old_ocr_runs_is_repaired():
    """UTF-8 bytes decoded as cp1252, as written by OCR runs before the fix."""
    assert repair_mojibake(MOJIBAKE) == CURLY
    # already-correct text must survive untouched
    assert repair_mojibake(CURLY) == CURLY
    assert repair_mojibake("naïve café") == "naïve café"


def test_smart_quotes_normalised():
    """Curly punctuation must not reach the word matcher as-is."""
    assert _clean("That’s a hell of a business.") == "That's a hell of a business."
    assert _clean("“Get out”") == '"Get out"'


def test_digits_are_not_mangled():
    """Years and counts must survive: only letter-flanked zeros are fixed."""
    assert _clean("in 2003 he lost 10 men") == "in 2003 he lost 10 men"


def test_srt_roundtrip(tmp_path):
    """OCR output is cached as SRT, so it must survive a write/read cycle."""
    cues = [Cue(1_000, 3_500, "Son of a bitch!"), Cue(4_000, 5_250, "What the hell?")]
    path = write_srt(cues, tmp_path / "out.srt")

    reparsed = parse_srt(path)
    assert len(reparsed) == 2
    assert reparsed[0].startMs == 1_000
    assert reparsed[0].endMs == 3_500
    assert reparsed[0].text == "Son of a bitch!"
    assert reparsed[1].text == "What the hell?"


def test_parsing_repairs_a_mojibake_srt(tmp_path):
    path = tmp_path / "broken.srt"
    path.write_text(
        f"1\n00:00:01,000 --> 00:00:03,000\n{MOJIBAKE}\n", encoding="utf-8"
    )
    assert parse_srt(path)[0].text == CURLY


def test_srt_timestamp_format(tmp_path):
    path = write_srt([Cue(3_661_042, 3_662_000, "x")], tmp_path / "t.srt")
    assert "01:01:01,042 --> 01:01:02,000" in path.read_text(encoding="utf-8")


def _tracks(*rows):
    """(index, packets, bytes) rows -> the shape subtitle_packet_counts returns."""
    return {
        i: {"codec": "dvd_subtitle", "packets": n, "bytes": b, "language": "eng",
            "commentary": False}
        for i, n, b in rows
    }


@pytest.mark.parametrize("tracks, expected", [
    # Counts from real discs. Trivia track ten times fuller than the dialogue:
    (_tracks((4, 1095, 2598832), (7, 12570, 69702274)), 4),
    # ...behind a leading track of thousands of blank frames:
    (_tracks((3, 3606, 200988), (4, 1169, 2979576), (7, 11223, 40642104)), 4),
    # Commentary fuller than the dialogue:
    (_tracks((7, 881, 2241696), (10, 2104, 7078644)), 7),
    (_tracks((7, 1866, 6034296), (8, 1377, 4434284), (12, 2321, 10050168)), 7),
    # Dialogue sits between two forced tracks:
    (_tracks((5, 12, 11948), (6, 1333, 3319768), (10, 12, 18636)), 6),
    # A sizeable forced track first must not beat the dialogue:
    (_tracks((5, 188, 476364), (8, 1854, 5028388)), 8),
    # A short episode: nothing reaches feature length, so the fullest wins:
    (_tracks((2, 60, 90000), (3, 240, 600000)), 3),
])
def test_dialogue_beats_commentary_trivia_and_blank_tracks(monkeypatch, tracks, expected):
    monkeypatch.setattr(vobsub, "subtitle_packet_counts", lambda _p: tracks)
    assert vobsub.find_image_subtitle_stream(Path("film.mkv")) == expected


def test_track_labelled_commentary_is_never_read(monkeypatch):
    tracks = _tracks((3, 2000, 6000000), (4, 1200, 3000000))
    tracks[3]["commentary"] = True
    monkeypatch.setattr(vobsub, "subtitle_packet_counts", lambda _p: tracks)
    assert vobsub.find_image_subtitle_stream(Path("film.mkv")) == 4


def test_commentary_labels_are_recognised():
    assert is_commentary_track({"tags": {"title": "Director's Commentary"}})
    assert is_commentary_track({"disposition": {"comment": 1}})
    assert not is_commentary_track({"tags": {"title": "English (SDH)"}})
    assert not is_commentary_track({})


def test_a_read_that_stops_partway_is_an_error():
    with pytest.raises(RuntimeError, match="covered only 140s"):
        check_read_complete(140_574, 6560.0)
    with pytest.raises(RuntimeError, match="dropped partway"):
        check_read_complete(6_000_000, 6560.0, "Error during demuxing: Invalid argument")


def test_a_complete_read_passes():
    check_read_complete(5_900_000, 6560.0)  # the rest is credits
    check_read_complete(5_900_000, 6560.0, "non monotonically increasing dts")
    check_read_complete(0, 0.0)  # unknown duration: nothing to judge against


def test_an_empty_saved_srt_is_ignored(tmp_path):
    film = tmp_path / "Some Film (2010).mkv"
    (tmp_path / "Some Film (2010).eng.srt").write_text("")
    assert external_srt(film) is None
    (tmp_path / "Some Film (2010).eng.srt").write_text("1\n")
    assert external_srt(film) is not None


def test_a_cut_off_ocr_read_is_retried_then_saved(monkeypatch, tmp_path):
    film = tmp_path / "Some Film (2010).mkv"
    film.write_bytes(b"x")
    calls = []

    def ocr(*_args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("subtitle read covered only 140s of a 6560s film")
        return [Cue(1000, 2000, "hello")]

    monkeypatch.setattr(subtitle_engine, "find_text_subtitle_stream", lambda *_a: None)
    monkeypatch.setattr(subtitle_engine, "find_image_subtitle_stream", lambda *_a: 4)
    monkeypatch.setattr(subtitle_engine, "ocr_subtitle_stream", ocr)
    monkeypatch.setattr(retry, "BACKOFFS_S", (0.0,))
    cues, out = subtitle_engine.SubtitleEngine()._load_cues(film, "eng", lambda *_a: None)
    assert len(calls) == 2 and [c.text for c in cues] == ["hello"] and out.stat().st_size > 0
