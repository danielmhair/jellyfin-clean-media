"""Find missed words: Claude reads the whole film's dialogue for profanity.

The word-list passes (subtitles, whisper) can only flag what is on the list
and spelled the way the list expects. They miss:

* variants and spellings the list doesn't have ("effin'", "a-hole");
* words the speech model sanitised ("God" heard and written as "gosh");
* words that are in the audio but not the subtitles, or the reverse.

The double-check (verify engine) can't help with any of those, because it
only sees what was already flagged. This pass gives a strong model the
*whole* dialogue — every subtitle line and every transcript segment, with
ids — and asks for every instance. Anything not already flagged becomes a
new finding, timed to the spoken word wherever the transcript has it.

Text only (no images), so a full film is ~$0.25 on Opus 5.6. Like every
other engine, its findings are proposals: nothing is acted on until the
administrator approves it.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from .. import cloud
from .. import filters as F
from ..models import Segment, Timeline
from .base import EngineAdapter, ProgressCb
from .profanity import MILD_WORDS, normalize, resolve_flags

#: Lines per request. Small enough that the model reads every line closely;
#: big enough that a film is a dozen requests, not hundreds.
CHUNK_LINES = 300
PAD_MS = 120
#: A finding already within this distance of the same word is not "missed".
SAME_SPOT_MS = 1500
WORD_ENGINES = {"subtitles", "whisper", "dialogue", "manual"}

SCHEMA = {
    "type": "object",
    "properties": {
        "found": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "string"},
                    "word": {"type": "string"},
                    "speech_word": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": sorted(F.DIALOGUE_KINDS),
                    },
                    "note": {"type": "string"},
                },
                "required": ["line", "word", "speech_word", "kind", "note"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["found"],
    "additionalProperties": False,
}


def _system(extra: set[str]) -> str:
    """Ask for EVERY language category, always. Which ones become findings is
    decided afterwards by the filters, so changing a tick later re-applies
    from the saved results instead of reading the dialogue again."""
    wanted = [
        "- profanity: swearing and cursing in any spelling or variant "
        "(f-word and its forms, s-word, a-word, b-word, d-word, hell, damn, "
        "bastard, crap-level words, minced forms like \"effin'\" or \"a-hole\")",
        "- blasphemy: God, Jesus, Christ, Lord etc. used as an exclamation or "
        "curse (\"oh my God\", \"Jesus!\", \"for Christ's sake\"); NOT in "
        "prayer, worship or sincere talk about faith",
        "- crude: childish insults and toilet words (" + ", ".join(sorted(MILD_WORDS))
        + "), and crude anatomical words used vulgarly",
        "- slur: racial, ethnic, homophobic or other bigoted slurs",
        "- sexual: crude sexual words, explicit sexual references, sexual jokes "
        "and innuendo, talk about affairs or STDs",
        "- implied_sex: dialogue making clear that sex happens or happened "
        "(off screen)",
        "- violence_talk: graphic descriptions of violence or torture, serious "
        "threats to kill or hurt, talk of suicide or self-harm",
        "- drug_talk: talk about using, buying or making illegal drugs, or "
        "underage drinking",
    ]
    if extra:
        wanted.append("- profanity: also these words the family added: " + ", ".join(sorted(extra)))
    return (
        "You read a film's dialogue for a family's home content filter, so "
        "a parent can mute or skip what they don't want their children to hear. "
        "You get two transcripts of the same film, each line with an id: "
        "SUBTITLES (written by people: accurate words, rough timing) and "
        "SPEECH (automatic: good timing, but it mishears and softens words, "
        "e.g. writes \"gosh\" or \"fudge\" for what was really said).\n\n"
        "Report every instance of:\n" + "\n".join(wanted) + "\n\n"
        "Rules:\n"
        "- One entry per instance, in the line it occurs. If something appears in "
        "both transcripts, report it once, preferring the SPEECH line (better "
        "timing); report from SUBTITLES when the speech line misheard it.\n"
        "- \"word\" is the exact word or short phrase to mute, as actually said "
        "(use the subtitles to correct a misheard speech line). For a whole-line "
        "category (implied_sex, violence_talk, drug_talk) give its key word.\n"
        "- Not profanity: \"hell\" about the afterlife, \"damn\" as in a dam, "
        "\"ass\" meaning a donkey, \"bitch\" for a female dog, words in a "
        "title or sign read aloud literally.\n"
        "- \"speech_word\": how the SPEECH transcript wrote this same word at "
        "that moment (e.g. \"gosh\" for a spoken \"God\", or the word itself), "
        "or \"\" if the speech transcript doesn't have it. Used to time the mute.\n"
        "- \"note\" under 12 words: why it counts.\n"
        "- If nothing qualifies, return an empty list."
    )


def enabled_dialogue(stored) -> frozenset[str]:
    """Language categories that are on: the Filters settings, with the older
    blasphemy / mild-words toggles honoured until those are saved there."""
    overrides = dict(getattr(stored, "filters", {}) or {})
    overrides.setdefault("blasphemy", bool(stored.profanityIncludeBlasphemy))
    overrides.setdefault("crude_language", bool(stored.profanityIncludeMild))
    return F.enabled_filters(overrides)


class DialogueEngine(EngineAdapter):
    name = "dialogue"
    reuse_results = False  # its input (transcripts, findings) changes

    def version(self) -> str:
        return "1.0"

    def health(self) -> dict[str, Any]:
        return {"available": cloud.configured(), "cloud": True}

    def capabilities(self) -> dict[str, Any]:
        return {
            "categories": ["profanity"],
            "actions": ["mute", "voice"],
            "options": {"model": "reader model (default: settings claudeVerifyModel)"},
        }

    # -- inputs -------------------------------------------------------------

    @staticmethod
    def _load_subtitles(media: Path) -> list[dict]:
        from .subtitles import external_srt, parse_srt

        candidates = list(media.parent.glob(media.stem + "*.srt"))
        ext = external_srt(media)
        if ext and ext not in candidates:
            candidates.insert(0, ext)
        for srt in candidates:
            try:
                cues = parse_srt(srt)
            except Exception:  # noqa: BLE001 — try the next file
                continue
            if cues:
                return [
                    {"id": f"S{i}", "start": c.startMs, "end": c.endMs, "text": c.text}
                    for i, c in enumerate(cues, 1)
                ]
        return []

    @staticmethod
    def _load_speech(media: Path) -> tuple[list[dict], list[dict]]:
        """(lines, words) from the whisper pass's cached transcript."""
        path = media.with_name(media.stem + ".whisper.json")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [], []
        lines, words = [], []
        for i, seg in enumerate(data.get("segments", []), 1):
            text = (seg.get("text") or "").strip()
            ws = seg.get("words") or []
            if not text and not ws:
                continue
            start = int(float(seg.get("start", ws[0]["start"] if ws else 0)) * 1000)
            end = int(float(seg.get("end", ws[-1]["end"] if ws else 0)) * 1000)
            lines.append({"id": f"A{i}", "start": start, "end": end, "text": text})
            for w in ws:
                words.append({
                    "word": normalize(w.get("word", "")),
                    "start": int(float(w["start"]) * 1000),
                    "end": int(float(w["end"]) * 1000),
                })
        return lines, words

    # -- timing ---------------------------------------------------------------

    @staticmethod
    def _close(a: str, b: str) -> bool:
        a, b = normalize(a), normalize(b)
        if not a or not b:
            return False
        if a == b:
            return True
        short, long_ = sorted((a, b), key=len)
        # Word forms ("fuck"/"fucking", "damn"/"damned") match; a short word
        # never matches inside a longer different one ("ass" vs "assume").
        if len(short) >= 4 and long_.startswith(short) and len(long_) - len(short) <= 4:
            return True
        # Transcription slips with the same start ("dammit"/"damnit").
        return len(short) >= 5 and a[:3] == b[:3] and len(long_) - len(short) <= 1

    def _place(
        self, line: dict, word: str, words: list[dict], spoken: str = ""
    ) -> tuple[int, int, str]:
        """Best (start, end) for ``word`` said during ``line``.

        ``spoken`` is how the speech transcript wrote it (Whisper softens
        "God" to "gosh"), so a word found in the subtitles still gets the
        spoken word's exact timing.
        """
        lo, hi = line["start"] - 1500, line["end"] + 1500
        near = [w for w in words if lo <= w["start"] <= hi]
        hits = [
            w for w in near
            if self._close(w["word"], word) or (spoken and self._close(w["word"], spoken))
        ]
        if hits:
            # Several matches in one line: the first not-yet-used one is the
            # caller's problem; here the earliest is the honest default.
            w = hits[0]
            return max(0, w["start"] - PAD_MS), w["end"] + PAD_MS, "word"
        text = line["text"]
        if len(text.split()) <= 1:
            return line["start"], line["end"], "line"
        # Estimate from the word's position in the line (subtitle timing is
        # rough, so this is the fallback, clearly marked for review).
        idx = text.lower().find(word.lower().split()[0][:4])
        frac = idx / max(1, len(text)) if idx >= 0 else 0.0
        span = line["end"] - line["start"]
        mid = line["start"] + int(span * frac)
        return max(0, mid - 400), mid + 700, "estimated"

    # -- pass -----------------------------------------------------------------

    def analyze(
        self,
        media_path: Path,
        fingerprint: str,
        options: dict[str, Any],
        progress: ProgressCb,
    ) -> tuple[Timeline, Optional[Path]]:
        from ..review import load_timeline
        from ..settings import get_settings

        stored = get_settings()
        model = options.get("model") or stored.claudeVerifyModel or cloud.OPUS
        _mild, _blasphemy, extra = resolve_flags(options)
        enabled = enabled_dialogue(stored)
        cache_path = media_path.with_name(media_path.stem + ".dialogue-sweep.json")
        reapply = bool(options.get("reapply"))
        if not reapply:
            cloud.require_key()
        subs = self._load_subtitles(media_path)
        speech, words = self._load_speech(media_path)
        if not subs and not speech:
            raise RuntimeError(
                "no dialogue to read yet: run a profanity pass (subtitles or "
                "speech) first, so there's a transcript"
            )

        # Interleave both transcripts by time and cut into chunks, so each
        # request holds the same stretch of film from both sources.
        lines = sorted(
            [dict(l, src="SUBTITLES") for l in subs] + [dict(l, src="SPEECH") for l in speech],
            key=lambda l: l["start"],
        )
        by_id = {l["id"]: l for l in lines}
        chunks = [lines[i:i + CHUNK_LINES] for i in range(0, len(lines), CHUNK_LINES)]
        system = _system(extra)
        meter = cloud.CostMeter()
        set_cost = getattr(progress, "set_cost", None)
        max_usd = float(options.get("maxUsd", stored.claudeMaxUsdPerFilm) or 0)
        progress(
            0.02,
            f"reading {len(subs)} subtitle line(s) and {len(speech)} speech line(s) "
            f"with {model} in {len(chunks)} part(s)",
        )

        found: list[dict] = []
        if reapply:
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                found = list(cached.get("found") or [])
            except (OSError, ValueError):
                raise RuntimeError(
                    "no saved dialogue results for this film yet — run "
                    "\"Find missed words\" first"
                )
            progress(0.9, f"re-applying filters to {len(found)} saved item(s) — no new read")
        else:
            import concurrent.futures as cf

            def read(chunk: list[dict]) -> list[dict]:
                text = "\n".join(
                    f"{l['id']} [{l['src']} {l['start'] / 1000:.1f}s] {l['text']}" for l in chunk
                )
                out = cloud.ask_json(
                    model, system, [{"type": "text", "text": text}], SCHEMA,
                    meter=meter, max_tokens=16000, effort="medium",
                )
                return (out or {}).get("found", [])

            started = time.monotonic()
            workers = max(1, min(6, int(stored.claudeConcurrency)))
            pool = cf.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dialogue")
            try:
                futures = [pool.submit(read, c) for c in chunks]
                done = 0
                for fut in cf.as_completed(futures):
                    try:
                        found += fut.result()
                    except cloud.CloudFatal as exc:
                        raise RuntimeError(f"stopped: {exc}") from exc
                    done += 1
                    if set_cost:
                        set_cost(meter.usd)
                    left = (len(chunks) - done) * (time.monotonic() - started) / done
                    progress(
                        0.02 + 0.9 * done / len(chunks),
                        f"{done}/{len(chunks)} parts read · {len(found)} word(s) heard · "
                        f"${meter.usd:.2f}" + (f" · ~{max(1, int(left))}s left" if done < len(chunks) else ""),
                    )
                    if max_usd > 0 and meter.usd >= max_usd:
                        raise RuntimeError(f"stopped at the ${max_usd:.2f} per-film Claude limit")
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

            # Keep everything the read found (every category), so a filter
            # ticked on later is a re-apply, not another paid read.
            try:
                tmp = cache_path.with_name(cache_path.name + ".tmp")
                tmp.write_text(json.dumps({"model": model, "found": found}), encoding="utf-8")
                os.replace(tmp, cache_path)
            except OSError:
                pass

        # Keep only what isn't already flagged at that moment.
        existing = load_timeline(media_path)
        prior = [
            s for s in (existing.segments if existing else [])
            if s.engine in WORD_ENGINES and s.engine != self.name
        ]

        def already(word: str, start: int) -> bool:
            for s in prior:
                if abs(s.startMs - start) <= SAME_SPOT_MS or (s.startMs <= start <= s.endMs):
                    flagged = (s.reasoning or "").split("]", 1)[0].lstrip("[")
                    if not flagged or self._close(flagged, word) or s.engine == "manual":
                        return True
            return False

        segments: list[Segment] = []
        used: set[tuple[int, int]] = set()
        for f in found:
            line = by_id.get(str(f.get("line", "")).strip())
            word = str(f.get("word", "")).strip()
            if not line or not word:
                continue  # the model named a line that doesn't exist
            start, end, how = self._place(line, word, words, str(f.get("speech_word") or ""))
            if (start, end) in used or already(word, start):
                continue
            used.add((start, end))
            kind = str(f.get("kind") or "profanity")
            category = F.DIALOGUE_KINDS.get(kind, "profanity")
            if category not in enabled:
                continue  # this family's filters don't count it
            segments.append(Segment(
                id=len(segments) + 1,
                startMs=start,
                endMs=end,
                category=category,
                # Word-level timing is as good as the speech pass's; a line or
                # estimated span needs a person to place the mute.
                confidence=1.0 if how == "word" else 0.5,
                engine=self.name,
                recommendedAction="mute",
                approved=None,
                reasoning=(
                    f"[{word}] {line['text'][:110]} — {kind}, missed by the word list"
                    f" ({f.get('note', '').strip()}; timing: {how})"
                ),
                engineRef=f"{normalize(word)}@{start // 500}",
            ))
        segments.sort(key=lambda s: s.startMs)
        for i, s in enumerate(segments, 1):
            s.id = i
        if set_cost:
            set_cost(meter.usd)
        progress(
            1.0,
            f"{len(segments)} missed word(s) found ({len(found)} heard in total) · ${meter.usd:.2f}",
        )
        return Timeline(mediaFingerprint=fingerprint, segments=segments), None

    def render(self, media_path, plan_path, timeline, output_path, progress) -> Path:
        from .mute_render import render_muted

        return render_muted(media_path, timeline, output_path, progress)
