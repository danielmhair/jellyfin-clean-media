"""The filter catalog: every category Clean Media can flag, and whether it's on.

Built from the VidAngel-style taxonomy in
plan/prds/2026-08-29-vidangel-filter-taxonomy.md. Each filter says how it is
detected:

* ``visual`` — derived in code from what the frame model *observed*
  (:data:`VISUAL_OBSERVATIONS`, :func:`visual_categories`). The model never
  answers "is this graphic violence?"; it answers "is blood visible?" and
  "is someone being hit, shot or stabbed?", and this module decides. That is
  the observation/policy split the project already relies on (models don't
  obey negative instructions; observations can be re-interpreted for free).
* ``dialogue`` — found in the speech/subtitles (word lists, and the Claude
  dialogue sweep's ``kind``).

Ticking a filter on or off changes what *counts*, never what is looked at:
every frame is observed for everything and every line is read for
everything, so a change applies to films already analyzed with no new scan
(see "Re-apply filters").

The local Ollama model only answers the original eight observations — a 4B
model loses accuracy with many questions per image — so the newer visual
categories need the Claude backend.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Filter:
    id: str
    group: str
    label: str
    description: str
    source: str  # "visual" | "dialogue"
    default: bool
    severity: int  # higher = more serious; picks a scene's headline category
    action: str = "skip"  # what an approved finding does by default
    tentative: bool = False  # a judgement call, reviewed as "maybe"
    color: str = "#8b98a5"
    glyph: str = "●"


FILTERS: tuple[Filter, ...] = (
    # -- Language ---------------------------------------------------------
    Filter("profanity", "Language", "Profanity", "Swearing and cursing, in any spelling.", "dialogue", True, 3, "mute", color="#4aa3ff", glyph="“”"),
    Filter("blasphemy", "Language", "Blasphemy", "God, Jesus, Christ… used as an exclamation or curse — not in prayer or sincere talk of faith.", "dialogue", False, 3, "mute", color="#5b8def", glyph="“”"),
    Filter("crude_language", "Language", "Childish / crude language", "Insults and toilet words you wouldn't want a 3-year-old repeating (stupid, idiot, shut up, poop…).", "dialogue", False, 1, "mute", color="#7fb3ff", glyph="“”"),
    Filter("slurs", "Language", "Racial slurs & bigoted language", "Racist, sexist or other discriminatory slurs.", "dialogue", True, 5, "mute", color="#2f6fd6", glyph="“”"),
    Filter("sexual_references", "Language", "Sexual references & innuendo", "Talk or jokes about sex, crude sexual words, innuendo.", "dialogue", True, 3, "mute", color="#6c8cff", glyph="“”"),
    Filter("violence_talk", "Language", "Violent descriptions & threats", "Graphic descriptions of violence, threats, talk of suicide.", "dialogue", False, 2, "mute", tentative=True, color="#9a86ff", glyph="“”"),
    Filter("drug_talk", "Language", "Drug & alcohol talk", "Talk about using or getting illegal drugs; underage drinking talk.", "dialogue", False, 1, "mute", tentative=True, color="#8fa8ff", glyph="“”"),
    # -- Sex ------------------------------------------------------------------
    Filter("suggestive", "Sex", "Sexually suggestive", "A body filmed as an object of desire, ogling, stripping, seductive posing.", "visual", True, 2, tentative=True, color="#e0b341", glyph="◐"),
    Filter("sex_implied", "Sex", "Implied sex", "Sex off-screen or just before/after: a couple in bed after, undressing each other, touching while kissing. Also from dialogue.", "visual", True, 4, color="#ff8a65", glyph="●"),
    Filter("sexual_activity", "Sex", "Sex shown", "Sex shown on screen, with or without nudity.", "visual", True, 6, color="#ff6b6b", glyph="●"),
    Filter("sexual_assault", "Sex", "Sexual assault", "Rape, attempted rape, molestation, or references to it.", "visual", True, 7, color="#d6336c", glyph="●"),
    # -- Nudity --------------------------------------------------------------
    Filter("nudity", "Nudity", "Nudity", "Bare breasts, buttocks or genitals on a real person (not statues or art).", "visual", True, 6, color="#ff5c8a", glyph="●"),
    Filter("nudity_implied", "Nudity", "Implied nudity", "Someone clearly undressed with private areas hidden — skinny dipping, bathing, behind a sheet.", "visual", True, 3, tentative=True, color="#ff8fb0", glyph="◐"),
    # -- Kissing -------------------------------------------------------------
    Filter("kissing", "Kissing", "Kissing", "Ordinary lip-to-lip kissing (not on the cheek or hand).", "visual", False, 1, color="#ffb37a", glyph="♥"),
    Filter("intense_kissing", "Kissing", "Passionate kissing", "Open-mouthed, sustained, making out.", "visual", True, 4, color="#ff9f45", glyph="♥"),
    # -- Immodesty -------------------------------------------------------------
    Filter("immodesty", "Immodesty", "Immodest clothing", "Underwear or lingerie only, bikinis and revealing swimsuits, very short shorts/skirts, overflowing cleavage.", "visual", True, 2, tentative=True, color="#f2c94c", glyph="◐"),
    Filter("immodesty_male", "Immodesty", "Male immodesty", "Briefs, Speedos, form-fitting underwear.", "visual", False, 2, tentative=True, color="#e8d27a", glyph="◐"),
    Filter("shirtless", "Immodesty", "Shirtless men", "Every bare male chest, even when not sexualised (sport, swimming, fighting).", "visual", False, 1, tentative=True, color="#d9c27a", glyph="◐"),
    # -- Violence ---------------------------------------------------------------
    Filter("violence", "Violence", "Violence (no blood)", "Fighting, shooting, stabbing, weapons used or held on someone — with no blood shown.", "visual", False, 3, color="#a78bfa", glyph="⚔"),
    Filter("violence_graphic", "Violence", "Graphic violence", "Violence with blood, bloody injuries, bloody bodies.", "visual", True, 5, color="#8b5cf6", glyph="⚔"),
    Filter("gore", "Violence", "Gore", "Severed body parts, exposed organs or brain, decapitation, excessive splatter.", "visual", True, 7, color="#e5484d", glyph="✦"),
    Filter("disturbing", "Violence", "Disturbing images", "Dead bodies, gross wounds or scars, objects stuck in people, mass graves, burning bodies.", "visual", True, 4, tentative=True, color="#7c3aed", glyph="✦"),
    # -- Alcohol & drugs -----------------------------------------------------
    Filter("alcohol", "Alcohol & drugs", "Drinking alcohol", "Someone drinking or holding an alcoholic drink.", "visual", False, 1, color="#4fb3a9", glyph="◆"),
    Filter("smoking", "Alcohol & drugs", "Smoking", "Cigarettes, cigars, vaping.", "visual", False, 1, color="#6fc2b8", glyph="◆"),
    Filter("drugs", "Alcohol & drugs", "Illegal drugs", "Using or handling illegal drugs, paraphernalia, injecting.", "visual", True, 4, color="#2a9d8f", glyph="◆"),
    # -- Other -------------------------------------------------------------------
    Filter("vulgar_gestures", "Other", "Vulgar gestures", "The middle finger, crotch grabbing, mimicking sex acts.", "visual", True, 3, color="#c08457", glyph="✋"),
    Filter("scary", "Other", "Frightening scenes", "Horror and jump-scare imagery meant to frighten: menacing monsters, ghosts, gruesome creatures.", "visual", False, 2, tentative=True, color="#8d6e63", glyph="☠"),
    Filter("medical", "Other", "Medical & bodily", "Needles going into skin, surgery, birth, gross bodily functions.", "visual", False, 1, tentative=True, color="#a1887f", glyph="✚"),
)

BY_ID: dict[str, Filter] = {f.id: f for f in FILTERS}
GROUPS: tuple[str, ...] = tuple(dict.fromkeys(f.group for f in FILTERS))
VISUAL_IDS = frozenset(f.id for f in FILTERS if f.source == "visual")
DIALOGUE_IDS = frozenset(f.id for f in FILTERS if f.source == "dialogue")
#: Categories the review UI also knows that aren't filters of their own.
EXTRA_CATEGORIES = {
    "needs_review": Filter("needs_review", "Other", "Needs a look", "The model declined to judge a frame.", "visual", True, 1, tentative=True, color="#9aa5b1", glyph="?"),
    "manual": Filter("manual", "Other", "Added by hand", "", "visual", True, 0, color="#8b98a5", glyph="✎"),
}


def enabled_filters(overrides: Optional[dict[str, bool]] = None) -> frozenset[str]:
    """The filter ids that are on: each one's default, overridden per id."""
    overrides = overrides or {}
    return frozenset(
        f.id for f in FILTERS if bool(overrides.get(f.id, f.default))
    )


def severity(category: str) -> int:
    f = BY_ID.get(category) or EXTRA_CATEGORIES.get(category)
    return f.severity if f else 0


def is_tentative(category: str) -> bool:
    f = BY_ID.get(category) or EXTRA_CATEGORIES.get(category)
    return bool(f and f.tentative)


def catalog() -> list[dict]:
    """For the settings page and the review page."""
    return [
        {
            "id": f.id, "group": f.group, "label": f.label, "description": f.description,
            "source": f.source, "default": f.default, "tentative": f.tentative,
            "color": f.color, "glyph": f.glyph, "severity": f.severity, "action": f.action,
        }
        for f in (*FILTERS, *EXTRA_CATEGORIES.values())
    ]


# -- visual: observations in, categories out ------------------------------

#: What the frame model is asked about every frame. The first eight are the
#: original set (the local model answers only those); the rest need Claude.
VISUAL_OBSERVATIONS: dict[str, str] = {
    "female_topless": "a woman's BARE breast or nipple is visible, OR she is clearly nude seen from behind with bare back and buttocks. A clothed back, straps, or a bare shoulder alone is false.",
    "buttocks_or_genitals": "actual BARE skin of buttocks or genitals is visible on a real person. Anyone clothed — trousers, shorts, a jumpsuit, tight outfit, underwear — is false.",
    "underwear_only": "a person is in bra/underwear/lingerie with nothing over it.",
    "male_shirtless": "a man's bare chest is visible.",
    "sex_act": "people are actively having sex or simulating it, or lying together in evident intimate physical contact in bed.",
    "kissing": "two people's LIPS ARE TOUCHING. Faces merely close, foreheads together, an embrace, or about-to-kiss is false.",
    "kissing_sexual": "lips are touching AND it is sustained open-mouthed kissing with roaming hands or partial undress.",
    "sexualised_framing": "the camera lingers on a real body as an object of desire — posing, stripping, ogling — not incidental (sport, fighting, washing, medical).",
    "implied_nudity": "a person is evidently undressed but private areas are hidden (behind a sheet, towel, water, furniture, careful framing). Someone simply in a bathrobe or fully covered by a towel is false.",
    "sex_implied": "a couple clearly just before or after sex — in bed together undressed, undressing each other, kissing while removing clothes. Two clothed people talking on a bed is false.",
    "sexual_assault": "someone is being sexually assaulted or forced into sexual contact.",
    "revealing_clothing": "a woman in a bikini or revealing swimsuit, very short shorts/skirt showing the buttocks, a bra-like top with bare midriff, or a focused shot of overflowing cleavage. Ordinary dresses, tank tops and natural cleavage are false.",
    "male_revealing": "a man in briefs, a Speedo, or form-fitting underwear.",
    "violence_action": "someone is being hit, kicked, shot, stabbed, choked or otherwise attacked right now, or a weapon is aimed at or held against a person. Sparring in sport, play-fighting and a holstered weapon are false.",
    "blood_visible": "blood or a bloody injury is visible on a real person or creature.",
    "gore": "dark, brutal violence: severed body parts, exposed organs or brain, a decapitation, torture, or a brutal killing with heavy blood. Ordinary fighting, gunfire, or a cut or bloody nose is false.",
    "dead_body": "a dead body is visible (not someone asleep or unconscious).",
    "disturbing_injury": "a gross wound or scar, an object stuck into a living person, a burning body, or a mass grave.",
    "alcohol": "someone is drinking, or holding, an alcoholic drink (beer, wine, spirits).",
    "smoking": "someone is smoking or holding a lit cigarette, cigar or vape.",
    "drugs": "illegal drugs, drug paraphernalia, or someone using or injecting drugs.",
    "vulgar_gesture": "someone is giving the middle finger, grabbing their crotch, or mimicking a sex act.",
    "frightening": "imagery meant to frighten: a menacing monster, ghost or gruesome creature, a horror jump-scare moment. Ordinary action and heroic CGI characters are false.",
    "medical": "a needle going into skin, surgery or a medical procedure on screen, childbirth, or gross bodily fluids.",
}

#: The calibration the frame model always gets (never admin-editable).
OBSERVE_NOTES = (
    "Judge real people and characters as the film presents them, including "
    "realistic CGI and practical effects. Ignore statues, paintings, "
    "mannequins, toys and cartoons inside the film for nudity. Content shown "
    "on a screen within the film (a TV, a phone) counts only if it is clearly "
    "visible."
)


#: Which observations each visual filter needs answered. The frame prompt asks
#: only for what the ticked filters need: fewer questions per image is cheaper
#: and keeps the model's attention on what this family actually filters.
#: (Nudity's observations are included wherever a filter is defined as
#: "not nudity", so that exclusion can still be decided.)
OBSERVATIONS_FOR: dict[str, tuple[str, ...]] = {
    "suggestive": ("sexualised_framing",),
    "sex_implied": ("sex_implied",),
    "sexual_activity": ("sex_act",),
    "sexual_assault": ("sexual_assault",),
    "nudity": ("female_topless", "buttocks_or_genitals"),
    "nudity_implied": ("implied_nudity", "female_topless", "buttocks_or_genitals"),
    "kissing": ("kissing", "kissing_sexual"),
    "intense_kissing": ("kissing_sexual",),
    "immodesty": ("underwear_only", "revealing_clothing", "female_topless", "buttocks_or_genitals"),
    "immodesty_male": ("male_revealing",),
    "shirtless": ("male_shirtless",),
    "violence": ("violence_action", "blood_visible"),
    "violence_graphic": ("blood_visible", "violence_action", "dead_body"),
    "gore": ("gore",),
    "disturbing": ("disturbing_injury", "dead_body", "blood_visible"),
    "alcohol": ("alcohol",),
    "smoking": ("smoking",),
    "drugs": ("drugs",),
    "vulgar_gestures": ("vulgar_gesture",),
    "scary": ("frightening",),
    "medical": ("medical",),
}


def observations_for(enabled) -> list[str]:
    """The observations to ask about for these enabled filters, in catalog order."""
    wanted = {o for f in enabled for o in OBSERVATIONS_FOR.get(f, ())}
    return [k for k in VISUAL_OBSERVATIONS if k in wanted]


def visual_categories(obs: dict) -> set[str]:
    """Every category these observations amount to (before filtering)."""
    o = {k: bool(v) for k, v in obs.items()}
    cats: set[str] = set()
    nude = o.get("female_topless") or o.get("buttocks_or_genitals")
    if o.get("sexual_assault"):
        cats.add("sexual_assault")
    if o.get("sex_act"):
        cats.add("sexual_activity")
    if o.get("sex_implied"):
        cats.add("sex_implied")
    if nude:
        cats.add("nudity")
    if o.get("implied_nudity") and not nude:
        cats.add("nudity_implied")
    if o.get("kissing_sexual"):
        cats.add("intense_kissing")
    elif o.get("kissing"):
        cats.add("kissing")
    if (o.get("underwear_only") or o.get("revealing_clothing")) and not nude:
        cats.add("immodesty")
    if o.get("male_revealing"):
        cats.add("immodesty_male")
    if o.get("sexualised_framing"):
        cats.add("suggestive")
    if o.get("male_shirtless"):
        cats.add("shirtless")
    if o.get("gore"):
        cats.add("gore")
    if o.get("blood_visible") and (o.get("violence_action") or o.get("dead_body")):
        cats.add("violence_graphic")
    elif o.get("blood_visible"):
        cats.add("violence_graphic")
    elif o.get("violence_action"):
        cats.add("violence")
    if o.get("disturbing_injury") or (o.get("dead_body") and not o.get("blood_visible")):
        cats.add("disturbing")
    for key, cat in (("alcohol", "alcohol"), ("smoking", "smoking"), ("drugs", "drugs"),
                     ("vulgar_gesture", "vulgar_gestures"), ("frightening", "scary"),
                     ("medical", "medical")):
        if o.get(key):
            cats.add(cat)
    return cats


def headline(categories: set[str]) -> Optional[str]:
    """The most serious of several categories (a frame/scene's label)."""
    return max(categories, key=lambda c: (severity(c), c)) if categories else None


# -- dialogue: the sweep's "kind" → filter -------------------------------------

DIALOGUE_KINDS: dict[str, str] = {
    "profanity": "profanity",
    "blasphemy": "blasphemy",
    "crude": "crude_language",
    "slur": "slurs",
    "sexual": "sexual_references",
    "implied_sex": "sex_implied",
    "violence_talk": "violence_talk",
    "drug_talk": "drug_talk",
}
