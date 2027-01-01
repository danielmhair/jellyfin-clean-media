"""Claude API access for the optional cloud backends.

Everything that talks to Anthropic goes through here, so pricing, error
handling and cost accounting live in one place:

* :func:`ask_json` sends one request and returns parsed JSON (structured
  outputs guarantee the shape), or ``None`` when the model declined.
* :class:`CostMeter` adds up what a pass has spent, from the token counts the
  API reports on every reply — never from an estimate.
* :func:`estimate_film` predicts what a film will cost *before* anything is
  sent, so the review page can show the price next to the button.

Errors are sorted into two kinds the engines act on differently:

* :class:`CloudTransient` (network, overload, rate limit after the SDK's own
  retries) is an ``OSError``, so the VLM pool's existing "host failed, retry
  the sample" path handles it unchanged.
* :class:`CloudFatal` (bad key, no credit, a malformed request) can never
  succeed on retry; the pass stops at once with the reason, instead of
  burning through every remaining frame with the same error.

This is opt-in. Nothing is sent unless the administrator picks the Claude
backend or queues a check — the default visual pass stays local (Ollama).
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

#: Model ids. Exact strings — never add a date suffix.
HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-6"
OPUS = "claude-opus-5-6"
#: The previous pair: still selectable, and what a declined 5.6 request may
#: fall back to (so its reply must be priced too).
SONNET_5_5 = "claude-sonnet-5-5"
OPUS_5_5 = "claude-opus-5-5"

#: USD per million tokens: (input, output, 5-minute cache write, cache read).
#: Haiku 5.5's prices are for prompts up to 100K tokens; ours are ~2K.
#: Output includes thinking tokens, which the API bills as output.
PRICES: dict[str, tuple[float, float, float, float]] = {
    HAIKU: (0.10, 0.50, 0.125, 0.01),
    SONNET: (2.00, 10.00, 2.50, 0.10),
    OPUS: (4.00, 20.00, 5.00, 0.20),
    SONNET_5_5: (2.00, 10.00, 2.50, 0.10),
    OPUS_5_5: (4.00, 20.00, 5.00, 0.20),
}

#: Models a pass may be configured with, for the settings UI.
VISION_MODELS = (HAIKU, SONNET, OPUS)
VERIFY_MODELS = (OPUS, SONNET, OPUS_5_5, SONNET_5_5)

#: Reply room added for a model that always thinks: thinking counts against
#: max_tokens, so a limit sized for the answer alone cuts it off.
THINKING_ROOM = 3000


class CloudFatal(RuntimeError):
    """A request that cannot succeed on retry (key, billing, bad request)."""


class CloudNoCredit(CloudFatal):
    """The account's credit is used up. The queue holds Claude work (instead
    of failing it) until the admin tops up and resumes."""


class CloudTransient(OSError):
    """A request that failed after retries but may work later."""


def price_of(model: str) -> tuple[float, float, float, float]:
    return PRICES.get(model, PRICES[OPUS])  # unknown: price high, never low


def usage_cost(model: str, usage: Any) -> float:
    """Dollars for one reply's ``usage`` block."""
    p_in, p_out, p_cw, p_cr = price_of(model)
    get = (lambda k: getattr(usage, k, 0) or 0) if not isinstance(usage, dict) else (
        lambda k: usage.get(k) or 0
    )
    return (
        get("input_tokens") * p_in
        + get("output_tokens") * p_out
        + get("cache_creation_input_tokens") * p_cw
        + get("cache_read_input_tokens") * p_cr
    ) / 1_000_000


@dataclass
class CostMeter:
    """Thread-safe running total for one pass. ``start`` carries a resumed
    pass's earlier spend so the total stays the film's real cost."""

    start: float = 0.0
    usd: float = 0.0
    calls: int = 0
    refusals: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self.usd = self.start

    def add(self, model: str, usage: Any, refused: bool = False) -> float:
        cost = usage_cost(model, usage)
        with self._lock:
            self.usd += cost
            self.calls += 1
            self.refusals += int(refused)
            self.tokens_in += int(getattr(usage, "input_tokens", 0) or 0) + int(
                getattr(usage, "cache_read_input_tokens", 0) or 0
            ) + int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
            self.tokens_out += int(getattr(usage, "output_tokens", 0) or 0)
        return cost


# -- client ---------------------------------------------------------------

_client_lock = threading.Lock()
_clients: dict[str, Any] = {}


def _api_key() -> Optional[str]:
    """The key from the plugin's settings, else the SDK's own resolution
    (ANTHROPIC_API_KEY, or an ``ant auth login`` profile)."""
    from .settings import get_settings

    key = (get_settings().anthropicApiKey or "").strip()
    return key or None


def configured() -> bool:
    """Whether a request has any credential to go out with."""
    return bool(_api_key() or os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


NO_KEY_MESSAGE = "no Claude API key: add one on the plugin's Advanced tab (Claude card), or set ANTHROPIC_API_KEY and restart the worker"


def require_key() -> None:
    """Fail a Claude pass up front, in plain words, when there is no key —
    instead of at the first request with the SDK's own wording."""
    if not configured():
        raise CloudFatal(NO_KEY_MESSAGE)


def client():
    import anthropic

    key = _api_key()
    cache_key = key or "<sdk-default>"
    with _client_lock:
        c = _clients.get(cache_key)
        if c is None:
            # The SDK retries 429/5xx/connection errors itself (honouring
            # retry-after); a frame that still fails is retried by the pool.
            kwargs: dict[str, Any] = {"max_retries": 5, "timeout": 90.0}
            if key:
                kwargs["api_key"] = key
            c = anthropic.Anthropic(**kwargs)
            _clients[cache_key] = c
        return c


def reset_clients() -> None:
    """Drop cached clients (after the API key setting changes)."""
    with _client_lock:
        _clients.clear()


def _spend_limit_errors() -> tuple:
    """The SDK's "spending limit reached" errors present in this version."""
    import anthropic

    names = ("EnforcedSpendLimitReachedError", "ContractSpendLimitReachedError",
             "LinkedOrganizationSpendLimitReachedError")
    found = tuple(getattr(anthropic, n) for n in names if hasattr(anthropic, n))
    return found or (_NeverRaised,)


class _NeverRaised(Exception):
    """Placeholder so the except clause stays valid on an SDK without them."""


_SPEND_LIMIT_ERRORS: tuple = (_NeverRaised,)


def _schema_format(schema: dict) -> dict:
    return {"type": "json_schema", "schema": schema}


def ask_json(
    model: str,
    system: str,
    content: list[dict],
    schema: dict,
    *,
    meter: Optional[CostMeter] = None,
    max_tokens: int = 1024,
    effort: str = "low",
) -> Optional[dict]:
    """One request, parsed. ``None`` means the model declined (a refusal).

    The system text carries the long, unchanging instructions and is marked
    for prompt caching, so a film's thousands of frame requests pay full
    input price for it once and ~10% after that.
    """
    import anthropic

    global _SPEND_LIMIT_ERRORS
    if _SPEND_LIMIT_ERRORS == (_NeverRaised,):
        _SPEND_LIMIT_ERRORS = _spend_limit_errors()

    system_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    messages = [{"role": "user", "content": content}]
    output_config: dict[str, Any] = {"effort": effort, "format": _schema_format(schema)}
    try:
        c = client()
        if model == HAIKU:
            # A per-frame yes/no judgement: thinking adds cost and latency for
            # no gain. Haiku 5.5 accepts "disabled" at effort high or below.
            resp = c.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system_blocks,
                messages=messages,
                thinking={"type": "disabled"},
                output_config=output_config,
            )
        else:
            # Opus/Sonnet can't turn thinking off; effort controls depth.
            # "default" fallbacks re-run a safety-classifier decline on a
            # model chosen by the API, inside the same call.
            resp = c.beta.messages.create(
                model=model,
                max_tokens=max_tokens + THINKING_ROOM,
                system=system_blocks,
                messages=messages,
                output_config=output_config,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
        raise CloudFatal(
            f"Claude rejected the API key (HTTP {exc.status_code}) — check it on "
            "the plugin's Advanced tab"
        ) from exc
    except anthropic.BadRequestError as exc:
        msg = exc.message or str(exc)
        if "credit" in msg.lower() or "billing" in msg.lower():
            raise CloudNoCredit(f"Claude account has no credit left: {msg}") from exc
        if "usage limits" in msg.lower():
            # The organization's own monthly limit arrives as a plain 400
            # ("You have reached your specified API usage limits. You will
            # regain access on ..."), not as one of the 429s below.
            raise CloudNoCredit(f"Claude spending limit reached: {msg}") from exc
        raise CloudFatal(f"Claude refused the request format: {msg}") from exc
    except _SPEND_LIMIT_ERRORS as exc:
        # The account's monthly spending limit (or a contract/linked-org
        # limit) is reached. These arrive as 429s, which would otherwise be
        # retried as a passing rate limit until the pass failed. Hold instead.
        raise CloudNoCredit(f"Claude spending limit reached: {exc.message}") from exc
    except anthropic.NotFoundError as exc:
        raise CloudFatal(f"model {model} is not available to this key: {exc.message}") from exc
    except (anthropic.APIConnectionError, anthropic.APITimeoutError) as exc:
        raise CloudTransient(f"could not reach Claude: {exc}") from exc
    except anthropic.APIStatusError as exc:
        if exc.status_code in (402,):
            raise CloudNoCredit(f"Claude account has no credit left: {exc.message}") from exc
        # 429/5xx that survived the SDK's retries.
        raise CloudTransient(f"Claude API error {exc.status_code}: {exc.message}") from exc
    except anthropic.CredentialsError as exc:  # no key anywhere
        raise CloudFatal(NO_KEY_MESSAGE) from exc
    except TypeError as exc:
        # The SDK raises a bare TypeError ("Could not resolve authentication
        # method...") when it finds no key at request time.
        if "authentication" in str(exc).lower():
            raise CloudFatal(NO_KEY_MESSAGE) from exc
        raise

    billed_model = getattr(resp, "model", None) or model
    refused = resp.stop_reason == "refusal"
    if meter is not None:
        meter.add(billed_model if billed_model in PRICES else model, resp.usage, refused)
    if refused:
        return None
    if resp.stop_reason == "max_tokens":
        raise CloudTransient(f"{model} ran out of room before answering")
    if resp.stop_reason == "schema_enforcement_failed":
        # 5.6 models can stop without matching the schema; the partial output
        # may still parse, so never read it. Retried like any passing error.
        raise CloudTransient(f"{model} did not produce a valid answer")
    # The last text block: on 5.6 an earlier one can hold unfinished JSON.
    text = next((b.text for b in reversed(resp.content) if getattr(b, "type", "") == "text"), "")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        # Structured outputs make this near-impossible; treat as transient.
        raise CloudTransient(f"{model} returned unparseable JSON: {text[:120]}") from exc


# -- estimates --------------------------------------------------------------

#: Visual tokens for one frame: Claude bills ceil(w/28) x ceil(h/28).
def image_tokens(width: int, height: int) -> int:
    return -(-width // 28) * -(-height // 28)


#: Average reply size for the per-frame JSON (measured: 136-151 across models).
FRAME_REPLY_TOKENS = 140
#: Average thinking + answer for one checked scene / word batch at medium effort.
VERIFY_SCENE_OUT = 700
VERIFY_WORDS_OUT = 1200
WORD_BATCH = 20
DIALOGUE_IN_PER_MIN = 1300
DIALOGUE_OUT_PER_PART = 2500


def estimate_film(
    frames: int,
    prompt_tokens: int,
    frame_w: int,
    frame_h: int,
    vision_model: str,
    verify_model: str,
    flagged_scenes: int,
    flagged_words: int,
    runtime_min: float = 0.0,
) -> dict:
    """Predicted dollars for one film: the frame pass and the check pass."""
    p_in, p_out, p_cw, p_cr = price_of(vision_model)
    img = image_tokens(frame_w, frame_h)
    per_frame = (prompt_tokens * p_cr + img * p_in + FRAME_REPLY_TOKENS * p_out) / 1_000_000
    vision = frames * per_frame + prompt_tokens * p_cw / 1_000_000

    v_in, v_out, _, _ = price_of(verify_model)
    scene = (3 * image_tokens(768, 432) + 900) * v_in / 1_000_000 + VERIFY_SCENE_OUT * v_out / 1_000_000
    batches = -(-flagged_words // WORD_BATCH) if flagged_words else 0
    words = batches * ((WORD_BATCH * 120 + 900) * v_in + VERIFY_WORDS_OUT * v_out) / 1_000_000
    return {
        "frames": frames,
        "visionModel": vision_model,
        "visionPerFrame": round(per_frame, 6),
        "visionUsd": round(vision, 2),
        "verifyModel": verify_model,
        "verifyScenes": flagged_scenes,
        "verifyWords": flagged_words,
        "verifyUsd": round(flagged_scenes * scene + words, 2),
        # Whole-dialogue sweep: both transcripts, ~1.3K input tokens per
        # minute of film, plus thinking/output per 300-line part.
        "dialogueUsd": round(
            (runtime_min * DIALOGUE_IN_PER_MIN + 1300) * v_in / 1_000_000
            + max(1, -(-int(runtime_min * 25) // 300)) * DIALOGUE_OUT_PER_PART * v_out / 1_000_000,
            2,
        ) if runtime_min else 0.0,
    }
