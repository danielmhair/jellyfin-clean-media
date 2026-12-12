"""Page loads must never wait on a NAS walk or a pile of sidecar reads.

Measured on a real 3,000-file SMB share: the index walk took ~85s and the
work-list's 124 sidecar reads ~55s, and both used to run inside whichever
request came first after a restart or after the 30-minute TTL.
"""

from __future__ import annotations

import threading
import time

import pytest

import worker.review as review
import worker.settings as worker_settings
from worker.models import Segment, Timeline


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_settings, "_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(worker_settings, "_current", None)
    root = tmp_path / "Movies"
    for i in range(3):
        film = root / f"Some Film {i} (2010)"
        film.mkdir(parents=True)
        (film / f"Some Film {i} (2010).mkv").write_bytes(b"x")
    monkeypatch.setenv("CLEANMEDIA_MEDIA_ROOTS", str(root))
    monkeypatch.setattr(review, "_summary_store", lambda: tmp_path / "summaries.json")
    monkeypatch.setattr(review, "_summary_cache", {})
    monkeypatch.setattr(review, "_summaries_loaded", False)
    monkeypatch.setattr(review, "_index_cache", None)
    monkeypatch.setattr(review, "_sidecar_cache", None)
    monkeypatch.setattr(review, "_index_roots_sig", None)
    return root


def _film(root, i):
    return root / f"Some Film {i} (2010)" / f"Some Film {i} (2010).mkv"


def _analyze(media, undecided=1):
    review.save_timeline(media, Timeline(mediaFingerprint="fp", segments=[
        Segment(id=n + 1, startMs=n * 1000, endMs=n * 1000 + 500, category="profanity",
                confidence=1, engine="whisper") for n in range(undecided)
    ]))


def test_walk_finds_every_film_and_sidecar(library):
    _analyze(_film(library, 1))
    index, sidecars = review._ensure_index(refresh=True)
    assert {p.name for p in index.values() if p.suffix == ".mkv"} == {
        f"Some Film {i} (2010).mkv" for i in range(3)
    }
    assert "some film 1 (2010).cleanmedia.json" in sidecars


def test_a_stale_index_is_served_at_once_and_refreshed_behind(library, monkeypatch):
    review._ensure_index(refresh=True)
    monkeypatch.setattr(review, "_index_built_at", time.monotonic() - review._INDEX_TTL_S - 1)
    gate = threading.Event()
    real = review._build_media_index

    def slow_walk():
        gate.wait(5)  # a NAS that takes its time
        return real()

    monkeypatch.setattr(review, "_build_media_index", slow_walk)
    started = time.monotonic()
    review.library_view()
    assert time.monotonic() - started < 1.0  # did not wait for the walk
    gate.set()
    for _ in range(50):
        if not review._refresh_running.is_set():
            break
        time.sleep(0.05)
    assert time.monotonic() - review._index_built_at < 5  # refreshed in the background


def test_newly_analyzed_film_lists_immediately(library):
    assert review.library_view()["total"] == 0
    _analyze(_film(library, 2))  # e.g. a job just finished
    view = review.library_view()
    assert view["total"] == 1 and view["items"][0]["undecidedCount"] == 1


def test_summaries_survive_a_restart_and_reread_only_what_changed(library, monkeypatch):
    for i in range(3):
        _analyze(_film(library, i), undecided=i + 1)
    review._ensure_index(refresh=True)
    review.warm_summaries()

    # "Restart": empty memory, same disk.
    monkeypatch.setattr(review, "_summary_cache", {})
    monkeypatch.setattr(review, "_summaries_loaded", False)
    reads = []
    real_load = review.load_timeline
    monkeypatch.setattr(review, "load_timeline", lambda m: reads.append(m.name) or real_load(m))
    review._ensure_index(refresh=True)
    review.library_view()
    assert reads == []  # all three answered from the saved cache

    # A sidecar changed behind the worker's back (another process, by hand).
    import json
    side = review.sidecar_for(_film(library, 0))
    data = json.loads(side.read_text())
    data["segments"].append({**data["segments"][0], "id": 9, "startMs": 9000, "endMs": 9500})
    time.sleep(0.02)
    side.write_text(json.dumps(data))
    review._ensure_index(refresh=True)
    view = {it["name"]: it for it in review.library_view()["items"]}
    assert reads == [_film(library, 0).name]  # only the changed one re-read
    assert view["Some Film 0 (2010)"]["undecidedCount"] == 2


def test_vlm_health_never_blocks(monkeypatch):
    from worker.engines import vlm_engine

    gate = threading.Event()
    monkeypatch.setattr(vlm_engine, "_probe_ollama", lambda: gate.wait(5))
    monkeypatch.setattr(vlm_engine, "_health_state", {"result": None, "at": 0.0, "probing": False})
    started = time.monotonic()
    out = vlm_engine.VLMEngine().health()
    assert time.monotonic() - started < 0.5
    assert out.get("checking") is True
    gate.set()


def test_localhost_becomes_ipv4_loopback():
    from worker.engines.vlm_engine import _loopback

    assert _loopback("http://localhost:11434") == "http://127.0.0.1:11434"
    assert _loopback("http://100.95.0.5:11434") == "http://100.95.0.5:11434"


def test_an_unreachable_media_folder_is_reported_and_retried_soon(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_settings, "_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(worker_settings, "_current", None)
    missing = tmp_path / "NAS share that is not mounted"
    monkeypatch.setenv("CLEANMEDIA_MEDIA_ROOTS", str(missing))
    monkeypatch.setattr(review, "_index_cache", None)
    monkeypatch.setattr(review, "_index_roots_sig", None)
    view = review.library_view()
    assert view["total"] == 0
    assert view["unreachableRoots"] == [str(missing)]
    # Not trusted for the full 30 minutes: due for a re-walk within ~a minute.
    age_allowed = review._INDEX_TTL_S - (time.monotonic() - review._index_built_at)
    assert age_allowed <= review._UNREACHABLE_RETRY_S + 1
