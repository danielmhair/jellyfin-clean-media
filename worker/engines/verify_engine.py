"""Second opinion: a larger Claude model re-checks only what was flagged.

The first passes are tuned for recall — a small vision model and a word
list flag anything that might be a problem. This pass sends *only* those
flagged items to a stronger model (Opus 5.5 by default):

* a flagged **scene** goes out as three frames from across its span, with
  the first pass's reason and the film's guide notes;
* flagged **words** go out in batches, each with the dialogue around it from
  both the subtitles and the speech transcript, so the model can tell a
  misheard word ("duck") or a non-profane use ("hell" about the afterlife,
  "God" in a prayer) from the real thing.

Each finding gets a ``verification`` note: confirmed, rejected or unsure,
with a reason. It is advice for the reviewer — this pass never approves or
rejects anything itself; the administrator still decides.

Cost scales with what was flagged, not with the film's length, which is
why the expensive model is affordable here.
"""

from __future__ import annotations

import base64
import concurrent.futures as cf
import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .. import cloud
from ..models import Segment, Timeline
from .base import EngineAdapter, ProgressCb

VISUAL_ENGINES = {"vlm", "pureframe"}
WORD_ENGINES = {"subtitles", "whisper", "dialogue"}
VISUAL_CATEGORIES = {
    "nudity", "sexual_activity", "intense_kissing", "suggestive",
    "violence", "gore", "needs_review",
}
#: What each category means, for the checker. Mirrors worker/policy.py.
CATEGORY_MEANING = {
    "nudity": "a real person's bare breasts, buttocks or genitals are visible",
    "sexual_activity": "people having or simulating sex, or in evident sexual contact in bed",
    "intense_kissing": "sustained open-mouthed or sexual kissing",
    "suggestive": "underwear/lingerie only, or a body filmed as an object of desire",
    "needs_review": "anything a parent would want to skip: nudity, sex, sexual framing",
    "violence": "violence on screen",
    "gore": "gore or graphic injury",
}
SCENE_FRAMES = 3
WORD_BATCH = cloud.WORD_BATCH
CONTEXT_MS = 6000

SCENE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["confirmed", "rejected", "unsure"]},
        "category": {
            "type": "string",
            "enum": sorted(VISUAL_CATEGORIES - {"needs_review"}) + ["none"],
        },
        "note": {"type": "string"},
    },
    "required": ["verdict", "category", "note"],
    "additionalProperties": False,
}
WORDS_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["confirmed", "rejected", "unsure"]},
                    "note": {"type": "string"},
                },
                "required": ["id", "verdict", "note"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

SCENE_SYSTEM = """You double-check a content filter for a family's home film library. A fast first-pass detector flagged a scene; you see frames from across it and decide whether the flag is right, so a parent can skip it with confidence.

Judge only real human bodies and what is actually visible. Statues, paintings, cartoons, mannequins and costumed or non-human creatures do not count. Clothing in an unusual colour is still clothing.

Verdicts:
- "confirmed": at least one frame plainly shows the flagged content (or a more serious category — say which in "category").
- "rejected": none of the frames show it; the first pass was wrong. Say what is actually there.
- "unsure": too dark, too small, or ambiguous to tell. A person will look.

"category" is the most serious category you can actually see, or "none". "note" is under 20 words, plain and factual."""

WORDS_SYSTEM = """You double-check a profanity filter for a family's home film library. Each item is a word a detector flagged, with the dialogue around it from the subtitles and/or a speech-to-text transcript (which mishears words, and sanitises some, e.g. "God" -> "gosh").

For each item decide:
- "confirmed": the word is really spoken there and is used as the flagged kind of language (profanity, blasphemy, a slur, crude or sexual language).
- "rejected": the transcript misheard it (e.g. "duck", "sheet"), or it is not used that way: "hell" about the afterlife, "God"/"Jesus" in prayer, reverence or discussion of faith, "ass" meaning a donkey, "damn" as in a dam.
- "unsure": the context can't settle it.

Return one result per item id, with a note under 15 words saying why."""


def _sidecar_lock():
    from ..review import SIDECAR_LOCK

    return SIDECAR_LOCK


class VerifyEngine(EngineAdapter):
    name = "verify"
    # Its input is the film's current findings, not the file: a re-run after
    # new findings must actually run, never hand back the last result.
    reuse_results = False

    def version(self) -> str:
        return "1.0"

    def health(self) -> dict[str, Any]:
        return {"available": cloud.configured(), "cloud": True}

    def capabilities(self) -> dict[str, Any]:
        return {
            "categories": [],
            "actions": [],
            "options": {
                "model": "checker model (default: settings claudeVerifyModel, Opus 5.5)",
                "recheck": "bool — also re-check findings that already have a verdict",
            },
        }

    # -- inputs -------------------------------------------------------------

    @staticmethod
    def _is_visual(s: Segment) -> bool:
        return s.engine in VISUAL_ENGINES or s.category in VISUAL_CATEGORIES

    @staticmethod
    def _transcript_window(media: Path, start_ms: int, end_ms: int) -> str:
        path = media.with_name(media.stem + ".whisper.json")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        lo, hi = (start_ms - CONTEXT_MS) / 1000, (end_ms + CONTEXT_MS) / 1000
        words = [
            w.get("word", "")
            for seg in data.get("segments", [])
            for w in seg.get("words", [])
            if lo <= float(w.get("start", -1)) <= hi
        ]
        return "".join(words).strip()

    @staticmethod
    def _subtitle_window(media: Path, start_ms: int, end_ms: int) -> str:
        from .subtitles import external_srt, parse_srt

        candidates = [p for p in media.parent.glob(media.stem + "*.srt")]
        ext = external_srt(media)
        if ext and ext not in candidates:
            candidates.insert(0, ext)
        for srt in candidates:
            try:
                cues = parse_srt(srt)
            except Exception:  # noqa: BLE001 — a bad sidecar srt just isn't context
                continue
            near = [
                c.text for c in cues
                if c.endMs >= start_ms - CONTEXT_MS and c.startMs <= end_ms + CONTEXT_MS
            ]
            if near:
                return " / ".join(near)
        return ""

    def _frames(self, media: Path, s: Segment) -> list[bytes]:
        from .vlm_engine import CLAUDE_FRAME_WIDTH, VLMEngine

        span = max(1, s.endMs - s.startMs)
        grab = VLMEngine()._grab
        out = []
        for i in range(SCENE_FRAMES):
            at = (s.startMs + span * (i + 1) / (SCENE_FRAMES + 1)) / 1000
            jpeg = grab(media, at, CLAUDE_FRAME_WIDTH)
            if jpeg:
                out.append(jpeg)
        return out

    # -- checks -------------------------------------------------------------

    def _check_scene(self, media: Path, s: Segment, model: str, guide: str, meter) -> dict:
        frames = self._frames(media, s)
        if not frames:
            return {"verdict": "unsure", "note": "could not read frames from the file"}
        content: list[dict] = []
        for jpeg in frames:
            content.append({
                "type": "image",
                "source": {"type": "base64", "media_type": "image/jpeg",
                           "data": base64.b64encode(jpeg).decode()},
            })
        meaning = CATEGORY_MEANING.get(s.category, s.category.replace("_", " "))
        text = (
            f"Flagged as: {s.category.replace('_', ' ')} — {meaning}.\n"
            f"First pass said: {(s.reasoning or '').strip()[:300]}\n"
            f"Frames are from {s.startMs / 1000:.0f}s to {s.endMs / 1000:.0f}s of the film."
        )
        if guide:
            text += (
                "\n\nParents' guide for the whole film (background only — it is not "
                f"evidence about these frames):\n{guide[:3000]}"
            )
        content.append({"type": "text", "text": text})
        verdict = cloud.ask_json(
            model, SCENE_SYSTEM, content, SCENE_SCHEMA,
            meter=meter, max_tokens=4000, effort="medium",
        )
        if verdict is None:
            return {"verdict": "unsure", "note": "the checker declined to judge this scene"}
        out = {"verdict": verdict["verdict"], "note": verdict["note"]}
        if verdict.get("category") and verdict["category"] not in ("none", s.category):
            out["category"] = verdict["category"]
        return out

    def _check_words(self, media: Path, batch: list[Segment], model: str, meter) -> dict[int, dict]:
        items = []
        for s in batch:
            word = (s.reasoning or "").split("]", 1)[0].lstrip("[").strip()
            items.append({
                "id": s.id,
                "flagged_word": word,
                "category": s.category,
                "at": f"{s.startMs / 1000:.1f}s",
                "subtitles_nearby": self._subtitle_window(media, s.startMs, s.endMs)[:500],
                "speech_transcript_nearby": self._transcript_window(media, s.startMs, s.endMs)[:500],
                "detector_note": (s.reasoning or "")[:200],
            })
        verdict = cloud.ask_json(
            model, WORDS_SYSTEM,
            [{"type": "text", "text": json.dumps(items, ensure_ascii=False, indent=1)}],
            WORDS_SCHEMA, meter=meter, max_tokens=8000, effort="medium",
        )
        if verdict is None:
            return {s.id: {"verdict": "unsure", "note": "the checker declined to judge this line"} for s in batch}
        wanted = {s.id for s in batch}
        out = {
            int(r["id"]): {"verdict": r["verdict"], "note": r["note"]}
            for r in verdict.get("results", [])
            if int(r.get("id", -1)) in wanted
        }
        for s in batch:  # anything the model skipped stays visibly unchecked
            out.setdefault(s.id, {"verdict": "unsure", "note": "the checker gave no answer for this one"})
        return out

    # -- persistence ----------------------------------------------------------

    @staticmethod
    def _record(media: Path, results: dict[int, dict], model: str) -> None:
        from ..review import load_timeline, save_timeline

        with _sidecar_lock():
            tl = load_timeline(media)
            if tl is None:
                return
            stamp = time.strftime("%Y-%m-%d")
            for s in tl.segments:
                if s.id in results:
                    s.verification = {**results[s.id], "model": model, "at": stamp}
            save_timeline(media, tl)

    # -- pass -----------------------------------------------------------------

    def analyze(
        self,
        media_path: Path,
        fingerprint: str,
        options: dict[str, Any],
        progress: ProgressCb,
    ) -> tuple[Timeline, Optional[Path]]:
        from ..guide import load_guide
        from ..review import MANUAL_ENGINE, load_timeline
        from ..settings import get_settings

        cloud.require_key()
        stored = get_settings()
        model = options.get("model") or stored.claudeVerifyModel or cloud.OPUS
        recheck = bool(options.get("recheck"))
        empty = Timeline(mediaFingerprint=fingerprint, segments=[])

        timeline = load_timeline(media_path)
        if timeline is None:
            progress(1.0, "nothing to check — analyze the film first")
            return empty, None
        targets = [
            s for s in timeline.segments
            if s.approved is None and s.engine != MANUAL_ENGINE
            and (recheck or not s.verification)
        ]
        scenes = [s for s in targets if self._is_visual(s)]
        words = [s for s in targets if not self._is_visual(s) and s.engine in WORD_ENGINES]
        if not scenes and not words:
            progress(1.0, "nothing to check — every finding is decided or already checked")
            return empty, None

        guide = load_guide(media_path)
        batches = [words[i:i + WORD_BATCH] for i in range(0, len(words), WORD_BATCH)]
        tasks: list[tuple[str, Any]] = [("scene", s) for s in scenes] + [("words", b) for b in batches]
        total_items = len(scenes) + len(words)
        meter = cloud.CostMeter()
        set_cost = getattr(progress, "set_cost", None)
        max_usd = float(options.get("maxUsd", stored.claudeMaxUsdPerFilm) or 0)
        counts = {"confirmed": 0, "rejected": 0, "unsure": 0}
        checked = 0
        started = time.monotonic()
        progress(0.02, f"checking {len(scenes)} scene(s) and {len(words)} word(s) with {model}")

        def run(kind: str, item):
            if kind == "scene":
                return {item.id: self._check_scene(media_path, item, model, guide, meter)}
            return self._check_words(media_path, item, model, meter)

        workers = max(1, min(8, int(stored.claudeConcurrency)))
        pool = cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="verify")
        try:
            futures = {pool.submit(run, k, it): (k, it) for k, it in tasks}
            for fut in cf.as_completed(futures):
                try:
                    results = fut.result()
                except cloud.CloudFatal as exc:
                    raise RuntimeError(f"stopped: {exc}") from exc
                except Exception as exc:  # noqa: BLE001 — one bad item is "unsure", not a failed pass
                    kind, it = futures[fut]
                    items = [it] if kind == "scene" else it
                    results = {s.id: {"verdict": "unsure", "note": f"check failed: {str(exc)[:80]}"} for s in items}
                self._record(media_path, results, model)
                for r in results.values():
                    counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
                checked += len(results)
                if set_cost:
                    set_cost(meter.usd)
                elapsed = time.monotonic() - started
                eta = ""
                if checked and checked < total_items:
                    eta = f" · ~{max(1, int((total_items - checked) * elapsed / checked))}s left"
                progress(
                    0.02 + 0.96 * checked / total_items,
                    f"{checked}/{total_items} checked · {counts['confirmed']} confirmed · "
                    f"{counts['rejected']} rejected · {counts['unsure']} unsure · "
                    f"${meter.usd:.2f}{eta}",
                )
                if max_usd > 0 and meter.usd >= max_usd:
                    raise RuntimeError(
                        f"stopped at the ${max_usd:.2f} per-film Claude limit; "
                        "checked items keep their verdicts — re-queue to finish"
                    )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        if set_cost:
            set_cost(meter.usd)
        progress(
            1.0,
            f"checked {checked}: {counts['confirmed']} confirmed, {counts['rejected']} "
            f"rejected, {counts['unsure']} unsure · ${meter.usd:.2f}",
        )
        return empty, None

    def render(self, media_path, plan_path, timeline, output_path, progress) -> Path:
        raise RuntimeError("the verify pass annotates findings; it has nothing to render")
