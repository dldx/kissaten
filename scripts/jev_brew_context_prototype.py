# Jev brew-context prototype — keep/discard relevance filter for the
# brew-assistant's `previous_brewing_notes`.

"""Standalone prototype: use TypeSafe's Jev System One model to decide which
of a user's past tasting sessions belong in the brew-assistant context, then
generate a brew recipe for one bean with the existing Gemini recipe agent.

This mirrors the experiment pattern of ``scripts/jev_native_prototype.py``:
standalone, read-only over ``frontend/local.db``, no existing source file is
modified.

Pipeline (mirrors the skill's "find and judge evidence" pattern):

1. Load all tasting sessions for a user from the frontend SQLite DB
   (Dexie mirror of ``tasting_sessions``).
2. Deterministic pre-filter in code (code owns exact lookups):
   - sessions for the SAME bean bypass Jev entirely (highest signal, cheap);
   - sessions whose note contains no brew parameters (gear/clicks/temps/pours)
     are dropped by regex — pure tasting impressions can't inform a recipe.
3. Jev fan-out over the remaining candidates: one small request per session,
   independent questions over the same state:
   - ``relevant``          Noul  — could this session inform THIS brew?
   - ``match_reason``      Choice — why it is (or isn't) relevant
   - ``dialing_signal``    Noul  — concrete parameters / self-corrections?
   - ``transferability``   Score — how much of the approach transfers (1-5)
4. Policy in code: keep ``relevant`` sessions, rank by ``transferability``,
   cap the "other beans" bucket at ``--top-n``.
5. Recipe generation with the SAME Gemini agent + prompt shape as
   ``src/kissaten/api/brew_assistant.py`` (recipe composer stays Gemini; Jev
   only curates context). Pass ``--no-jev`` to reproduce the current behavior
   (every session dumped into the buckets) for side-by-side comparison.

Requires ``TYPESAFE_API_KEY`` and ``GOOGLE_API_KEY`` in ``.env`` (loaded via
python-dotenv).

Usage:
    uv run python scripts/jev_brew_context_prototype.py \
        --user-email <user-email> --bean "Pangkhon" --exclude-last-session
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import statistics
import sys
import time
from enum import IntEnum
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

load_dotenv()

from pydantic import BaseModel, Field
from pydantic_ai import Agent, UseEnumMemberDocstrings
from pydantic_ai.models.google import GoogleModelSettings
from pydantic_ai.models.typesafe import TypeSafeModelSettings

# Reuse the production recipe models + system prompt + prompt shape verbatim so
# the comparison isolates ONLY the context-curation step.
from kissaten.api.brew_assistant import (
    BrewRecipeRequest,
    BrewRecipeResponse,
    get_assistant_prompt,
)

DB_DEFAULT = Path("frontend/local.db")

# ---------------------------------------------------------------------------
# Step 1 — load sessions
# ---------------------------------------------------------------------------


def load_custom_bean(db_path: Path, user_email: str, bean_name: str) -> dict | None:
    """Load a custom bean's full profile (process, variety, origins, notes)."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT c.bean_data FROM custom_beans c JOIN user u ON u.id = c.user_id
            WHERE u.email = ?
            """,
            (user_email,),
        ).fetchall()
    finally:
        conn.close()
    for (data,) in rows:
        d = json.loads(data)
        if (d.get("name") or "").strip().lower() == bean_name.strip().lower():
            return d
    return None


def load_bean_metadata(db_path: Path, user_email: str) -> dict[str, dict]:
    """bean_url_path -> catalog metadata (process, variety, origin, roast).

    Production beans come from the read-only prod DuckDB
    (``coffee_beans_with_origin``); user-submitted ``/custom/`` beans come
    from the frontend's ``custom_beans`` table. Together they cover every
    ``beanUrlPath`` referenced by the user's sessions — without this, Jev
    cannot judge process/origin similarity (it can only see one side).
    """
    import duckdb

    meta: dict[str, dict] = {}
    conn = duckdb.connect("data/kissaten.duckdb", read_only=True)
    try:
        rows = conn.execute(
            """
            SELECT bean_url_path, process, process_common_name, variety,
                   country_full_name, region, roast_level, tasting_notes
            FROM coffee_beans_with_origin
            WHERE bean_url_path IS NOT NULL
            """
        ).fetchall()
    finally:
        conn.close()
    for path, process, process_common, variety, country, region, roast, notes in rows:
        meta[path] = {
            "process": process,
            "process_common_name": process_common,
            "variety": variety,
            "origin": ", ".join(x for x in (country, region) if x) or None,
            "roast_level": roast,
            "tasting_notes": notes,
        }

    sconn = sqlite3.connect(db_path)
    try:
        rows = sconn.execute(
            """
            SELECT c.bean_data FROM custom_beans c JOIN user u ON u.id = c.user_id
            WHERE u.email = ?
            """,
            (user_email,),
        ).fetchall()
    finally:
        sconn.close()
    for (data,) in rows:
        d = json.loads(data)
        path = d.get("bean_url_path")
        if not path:
            continue
        org = (d.get("origins") or [{}])[0]
        meta[path] = {
            "process": org.get("process"),
            "process_common_name": None,
            "variety": org.get("variety"),
            "origin": ", ".join(
                x for x in (org.get("country_full_name"), org.get("region")) if x
            ) or None,
            "roast_level": d.get("roast_level"),
            "tasting_notes": d.get("tasting_notes"),
        }
    return meta


def load_sessions(db_path: Path, user_email: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT t.data, t.created_at
            FROM tasting_sessions t JOIN user u ON u.id = t.user_id
            WHERE u.email = ? AND t.deleted_at IS NULL
            ORDER BY t.created_at
            """,
            (user_email,),
        ).fetchall()
    finally:
        conn.close()
    sessions = []
    for data, _created in rows:
        d = json.loads(data)
        if (d.get("brewingNotes") or "").strip():
            sessions.append(d)
    return sessions


# ---------------------------------------------------------------------------
# Step 2 — deterministic pre-filter + formatting (mirrors the frontend's
# formatTastingForAI / isSameBeanAsSelected, simplified to the DB fields)
# ---------------------------------------------------------------------------

# Words that indicate the note contains brew parameters a recipe could reuse.
_BREW_PARAM_RE = re.compile(
    r"\b(clicks?|setting|\d+\s?C\b|°C|temp|bloom|pours?\b|pour\b|ratio|dripper"
    r"|v60|orea|origami|kalita|aeropress|espresso|lever|robot|flair|grind"
    r"|fine[r]?|coars[e]?|course[r]?|\d+\s?g\b|bars?|pre-?infusion|doses?|"
    r"minutes|mins?|:\d\d)\b",
    re.IGNORECASE,
)


def session_label(d: dict) -> str:
    return d.get("beanName") or d.get("sourceBean") or d.get("name") or "Unknown Bean"


def is_same_bean(d: dict, bean_name: str) -> bool:
    """Same-bean match, mirroring the frontend's name+roaster fallback logic."""
    t_name = (d.get("beanName") or d.get("sourceBean") or "").strip().lower()
    if not t_name:
        return False
    if bean_name.lower() not in t_name and t_name not in bean_name.lower():
        return False
    return True


# ---------------------------------------------------------------------------
# Device detector (deterministic, high precision, recall-floor only)
#
# Device families are enumerable tokens: code owns the lookup. The detector's
# verdict is ONLY used to guarantee same-device sessions are never dropped
# (policy floor) and to inject structured tokens into the Jev state. It never
# classifies extraction mode (percolation vs immersion vs hybrid) — an
# AeroPress can be brewed either way, so mode is a Jev question.
# ---------------------------------------------------------------------------

DEVICE_ALIASES = [  # (pattern, canonical family) — first match wins
    (r"caf[eé]lat\s+robot|\brobot\b", "cafela_robot"),
    (r"aero\s?press",                 "aeropress"),
    (r"\borea\b|\bbaby\s?o(rea|1)?\b", "orea"),
    (r"\bv60\b",                      "v60"),
    (r"relax\s+fruit",                "relax_fruit"),
    (r"\bkalita\b",                   "kalita"),
    (r"\bchemex\b",                   "chemex"),
    (r"\bespresso\b|\bflair\b",      "espresso"),
]

_ICE_RE = re.compile(r"\biced\b|\bover\s+ice\b|\bice\b", re.IGNORECASE)


def detect_device(text: str) -> str | None:
    for pattern, family in DEVICE_ALIASES:
        if re.search(pattern, text, re.IGNORECASE):
            return family
    return None


def detect_iced(text: str) -> bool:
    return bool(_ICE_RE.search(text))


def format_session(d: dict, meta: dict | None = None, device: str | None = None,
                   iced: bool = False) -> str:
    """Compact line-format of one session (the payload Jev/Gemini will see).

    ``meta`` is the bean-catalog metadata (process/variety/origin/roast) for
    the session's bean. The production frontend's formatTastingForAI includes
    this via t.beanData when available; most DB sessions lack it, so we
    restore it from the catalog — without it the recipe agent cannot apply
    its process/variety extraction theory to past sessions.
    ``device`` is the deterministic detector's family tag — a recall-floor
    token, never an extraction-mode verdict — shown as a bracket prefix so
    the recipe model can group methods at a glance.
    """
    tag = "|".join(x for x in (device, "iced" if iced else None) if x)
    prefix = f"[{tag}] " if tag else ""
    parts = [f"{prefix}On {(d.get('date') or '')[:10]}, brewed {session_label(d)}"
             f" by {d.get('roasterName') or 'Unknown Roaster'}"]
    if meta:
        details = []
        if meta.get("origin"):
            details.append(f"Origin: {meta['origin']}")
        if meta.get("process"):
            details.append(f"Process: {meta['process']}")
        if meta.get("variety"):
            details.append(f"Variety: {meta['variety']}")
        if meta.get("roast_level"):
            details.append(f"Roast Level: {meta['roast_level']}")
        if details:
            parts.append(" {" + " | ".join(details) + "}")
    profile = []
    basics = d.get("basics") or {}
    mouthfeel = d.get("mouthfeel") or {}
    if any(basics.values()):
        profile.append("Basics(" + ", ".join(f"{k}: {v}" for k, v in basics.items() if v) + ")")
    if any(mouthfeel.values()):
        profile.append("Mouthfeel(" + ", ".join(f"{k}: {v}" for k, v in mouthfeel.items() if v) + ")")
    if d.get("selectedNotes"):
        profile.append("Flavor Notes: " + ", ".join(d["selectedNotes"]))
    if profile:
        parts.append(f" [Profile: {' | '.join(profile)}]")
    parts.append(f' -> Note: "{(d.get("brewingNotes") or "").strip()}"')
    return "".join(parts)


# ---------------------------------------------------------------------------
# Step 3 — Jev judgment model (one request per session)
# ---------------------------------------------------------------------------

JevMatchReason = Literal[
    "same_bean",
    "same_producer_or_farm",
    "same_process",
    "similar_flavor_profile",
    "same_brewer_and_grinder",
    "general_brewing_style",
    "not_relevant",
]


class Transferability(UseEnumMemberDocstrings, IntEnum):
    """How much of the session's brewing approach transfers to the current brew."""

    nothing = 1
    """Different equipment (not the same brewer or grinder platform) AND an unrelated coffee style."""
    gear_only = 2
    """Overlaps only in equipment or generic habit; the coffee style is unrelated to `current_bean.process` or its flavour notes."""
    partially = 3
    """One meaningful overlap: EITHER the same brewer/grinder OR a related coffee character (neighbouring process or some shared flavour notes), not both."""
    mostly = 4
    """Same brewer/grinder AND a related coffee character (e.g. other manipulated/fermented-process lots, or matching fruit/floral notes)."""
    directly = 5
    """Same bean or same producer, OR a near-identical coffee profile (same process family and flavour notes) brewed on the same gear."""


class SessionJudgment(BaseModel):
    """Independent judgments about one past tasting session.

    Per-field descriptions ARE the questions; state paths are referenced with
    backticked dotted paths (``candidate_session.brewing_note`` etc.).
    Float fields bounded to [0, 1] map to raw Noul probabilities (no boolean
    thresholding), so the caller gets the model's actual confidence.
    """

    relevance: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "Probability that this past tasting session plausibly helps "
            "personalize a brew recipe for the `current_bean` for this user, "
            "brewed today on the requested device (see `current_bean." 
            "requested_brewer`/`requested_grinder`). Consider: same bean or "
            "producer, same or related process family (`current_bean.process`), "
            "similar flavour profile (`current_bean.tasting_notes`), the user's "
            "demonstrated approach on the same brewer/grinder, or the same brew "
            "format (iced, immersion, espresso). Say low only when the session "
            "has nothing to offer for THIS brew."
        ),
    )
    match_reason: JevMatchReason = Field(
        description=(
            "Primary reason for the `relevance` answer, judged from the "
            "catalog metadata of both beans. 'same_bean' means `candidate_session.bean_name` "
            "is the same coffee as `current_bean.bean_name`; 'same_producer_or_farm' means "
            "the same producer/farm; 'same_process' means "
            "`candidate_session.bean_process` (or its common name) is the same "
            "process family as `current_bean.process`; 'similar_flavor_profile' means "
            "`candidate_session.bean_tasting_notes` or the session's flavor_notes overlap "
            "`current_bean.tasting_notes`; 'same_brewer_and_grinder' means the note shows "
            "the user's approach on the exact brewer/grinder being used today; "
            "'general_brewing_style' means only general tendencies connect them; "
            "'not_relevant' means no meaningful connection."
        ),
    )
    dialing_signal: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "Probability that `candidate_session.brewing_note` contains "
            "concrete, reusable brewing parameters (dose, water, temperature, "
            "grind clicks, pour structure, timings) or an explicit "
            "self-correction for a next brew ('next time ...', 'a bit "
            "over/under extracted'). Pure tasting impressions without "
            "parameters score low."
        ),
    )
    transferability: Transferability = Field(
        description=(
            "How much of this session's brewing approach would transfer to a "
            "new brew of `current_bean` on the user's equipment, judged from "
            "the note and the session's context. 1 = nothing transfers ... "
            "5 = directly transferable (same bean/producer or near-identical "
            "profile on the same gear). See member docstrings for the levels."
        ),
    )
    same_extraction_mode: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "Probability that `candidate_session.brewing_note` describes the "
            "same EXTRACTION MODE as the user's requested brew "
            "(`current_bean.request_format_notes`). Modes: percolation = "
            "water flows through a coffee bed into the vessel; immersion = "
            "grounds steep in the full water volume before separation; "
            "hybrid = both in sequence; pressure = espresso. Judge the "
            "PROCEDURE described in the note, not the device name alone — "
            "the same device (e.g. an AeroPress) can be brewed as "
            "percolation or immersion. If the request does not specify a "
            "mode, assume the device's conventional mode."
        ),
    )


JUDGMENT_INSTRUCTIONS = (
    "You are judging whether one archived coffee-tasting session is useful "
    "context for personalizing a brew recipe for the user's CURRENT bean. "
    "The user is an experienced home brewer; their notes are terse and assume "
    "familiarity with their own gear (e.g. 'Baby O' = Baby Orea brewer, 'ZP6' "
    "= 1Zpresso ZP6 grinder, clicks = grind setting). Judge relevance for "
    "LEARNING HOW THIS USER LIKES TO BREW, not for taste description. Answer "
    "each question independently."
)

# ---------------------------------------------------------------------------
# Step 4 — policy in code
# ---------------------------------------------------------------------------


async def judge_sessions(candidates: list[dict], bean_state: dict, bean_meta: dict[str, dict], concurrency: int = 8) -> list[tuple[dict, SessionJudgment]]:
    sem = asyncio.Semaphore(concurrency)

    async def one(d: dict) -> tuple[dict, SessionJudgment]:
        catalog = bean_meta.get(d.get("beanUrlPath") or "", {})
        state = {
            "current_bean": bean_state,
            "candidate_session": {
                "date": (d.get("date") or "")[:10],
                "bean_name": session_label(d),
                "roaster": d.get("roasterName") or "Unknown Roaster",
                "bean_process": catalog.get("process"),
                "bean_process_common_name": catalog.get("process_common_name"),
                "bean_variety": catalog.get("variety"),
                "bean_origin": catalog.get("origin"),
                "bean_roast_level": catalog.get("roast_level"),
                "bean_tasting_notes": catalog.get("tasting_notes"),
                "brewing_note": (d.get("brewingNotes") or "").strip(),
                "device": detect_device(d.get("brewingNotes") or ""),
                "iced": detect_iced(d.get("brewingNotes") or ""),
                "flavor_notes": d.get("selectedNotes") or [],
                "basics": {k: v for k, v in (d.get("basics") or {}).items() if v},
                "mouthfeel": {k: v for k, v in (d.get("mouthfeel") or {}).items() if v},
            },
        }
        agent = Agent(
            "typesafe:jev-latest",
            output_type=SessionJudgment,
            instructions=JUDGMENT_INSTRUCTIONS,
            model_settings=TypeSafeModelSettings(decision_boolean_threshold=0.5),
        )
        async with sem:
            result = await agent.run(json.dumps(state, ensure_ascii=False))
        return d, result.output

    return await asyncio.gather(*(one(d) for d in candidates))


def apply_policy(
    judged: list[tuple[dict, SessionJudgment]],
    top_n: int,
    device_match_ids: set[int],
    rare_device: bool,
) -> list[tuple[dict, SessionJudgment]]:
    """Code owns the policy. Device detector = recall floor, Jev = semantics.

    Rare same-device sessions (count <= device floor max) are ALWAYS kept —
    the detector guarantees a rare-method session is never dropped even when
    Jev's bean-similarity-dominated relevance undervalues it. When the device
    is common in history (e.g. requesting the user's daily driver), there is
    no floor and ranking is pure relevance, as before.

    ``same_extraction_mode`` (Jev's semantic judgment of the described
    procedure — percolation/immersion/hybrid/pressure) influences RANKING
    ORDER only, never keep/discard: under-ranking is recoverable, dropping
    is not.
    """
    mode_key = lambda dj: (  # noqa: E731
        dj[1].same_extraction_mode >= 0.5,
        dj[1].relevance,
        int(dj[1].transferability),
        dj[1].dialing_signal,
        dj[0].get("date") or "",
    )
    rel_key = lambda dj: (  # noqa: E731
        dj[1].relevance,
        int(dj[1].transferability),
        dj[1].dialing_signal,
        dj[0].get("date") or "",
    )
    if rare_device:
        forced = sorted((dj for dj in judged if id(dj[0]) in device_match_ids), key=mode_key, reverse=True)
        rest = sorted((dj for dj in judged if id(dj[0]) not in device_match_ids), key=mode_key, reverse=True)
        forced = forced[:top_n]
        return forced + rest[:max(0, top_n - len(forced))]
    return sorted(judged, key=rel_key, reverse=True)[:top_n]


PROMPT_VARIANTS = {
    "current": get_assistant_prompt,
    "improved": lambda: get_assistant_prompt() + """

8. PERSONAL HISTORY ANALYSIS (do this before choosing any parameter):
   Treat `previous_brewing_notes` as DATA, not flavor text:
   - Extract every explicit parameter from the notes (temperature, grind
     clicks/settings, dose, water, pour count, total time) and compute the
     user's demonstrated ranges ON THE SAME GRINDER AND BREWER.
   - If several past sessions on the same brewer+grinder cluster on settings
     (e.g. "ZP6 4.5-5.2, 88-92C"), that cluster is the user's demonstrated
     baseline. Treat it as a strong constraint: deviate ONLY when THIS bean's
     process/roast genuinely demands it, and state the deviation + reason in
     the `introduction`.
   - Weight sessions of similar process family (see the per-note context)
     most heavily. Self-corrections ("next time ...", "a bit over/under
     extracted", "maybe lower temp next time") tell you the direction the
     user wants to move — honor them explicitly in the recipe.
   - If the user consistently brews cooler (or coarser/finer) than your
     extraction-theory default for a process family, THE USER WINS.
   - A consistent user pattern beats your theory default even for a process
     family the user has rarely brewed; note the extrapolation in the
     `introduction`.
""",
}


# Theory temperature ranges appear as parentheticals in §1 of the production
# prompt (e.g. "(93°C-96°C for light roasts)"). When the user's own history is
# rich enough, we strip them so the model derives temperature from the user's
# sessions instead of anchoring on the theory defaults.
_TEMP_RANGE_RE = re.compile(r"\s*\(\d+\s*°?C[^)]*\d+\s*°?C[^)]*\)", re.IGNORECASE)


def build_system_prompt(base: str, drop_theory_temps: bool) -> str:
    if not drop_theory_temps:
        return base
    stripped = _TEMP_RANGE_RE.sub("", base)
    return stripped + """

9. TEMPERATURE SOURCE (history-rich user):
   The user's history above contains enough explicit temperature data points.
   Do NOT default to standard theory temperatures: derive the target water
   temperature from `previous_brewing_notes` (see PERSONAL HISTORY ANALYSIS),
   weighting same-process-family sessions and self-corrections highest. State
   in the `introduction` which history drove the temperature choice.
"""


# Brew-parameter regex for the pre-filter (reuse for richness detection).
def count_temp_notes(notes: list[str]) -> int:
    pat = re.compile(r"\b\d{2}\s*°?C\b", re.IGNORECASE)
    return sum(1 for n in notes if pat.search(n))


# ---------------------------------------------------------------------------
# Synthetic-user simulation: an unconventional, consistent style that directly
# contradicts the extraction-theory defaults (80C main water + 60C cold bloom
# + short ratios vs theory's "washed light roast -> 93-96C"). Sessions use
# REAL catalog beans (so metadata enrichment applies) and span multiple
# process families, so the style is clearly user-level, not process-level.
# ---------------------------------------------------------------------------

SYNTHETIC_SESSIONS = [
    # (bean-name fragment for catalog lookup, date, note in the user's voice)
    ("bette buna lacto", "2026-09-05",
     "Baby O, 18g, 230g, cold bloom 60C 50g then 180g at 80C. 2:30 total. Incredible sweetness, zero astringency."),
    ("la muralla", "2026-09-18",
     "Baby Orea, 15g, 195g, 60C bloom 45s, then 80C main pours. 2:20. Best brew yet."),
    ("tyoxi", "2026-10-01",
     "Baby O, 15g, 200g, 60C cold bloom, 80C main, 3 pours. 2:15. Very sweet, no astringency."),
    ("karumandi", "2026-10-14",
     "V60, 16g, 210g, 60C bloom, 80C main pours. 2:20. Bright and clean — washed at 80C works great."),
    ("guji megadu", "2026-10-27",
     "Baby Orea, 15g, 200g, 60C cold bloom then 80C pours. 2:15. Dialed."),
    ("cherry kiss", "2026-11-05",
     "Tried 92C by habit last week — way too harsh and astringent. Back to 80C with the cold 60C bloom. Much better."),
    ("mozambique", "2026-11-15",
     "Baby O, 15g, 200g, cold 60C bloom, 80C pours. 2:20. Juicy."),
]


def build_synthetic_sessions() -> list[dict]:
    import duckdb
    conn = duckdb.connect("data/kissaten.duckdb", read_only=True)
    sessions = []
    try:
        for fragment, date, note in SYNTHETIC_SESSIONS:
            row = conn.execute(
                "SELECT bean_url_path, name, roaster FROM coffee_beans_with_origin "
                "WHERE lower(name) LIKE ? LIMIT 1",
                (f"%{fragment}%",),
            ).fetchone()
            if not row:
                print(f"warning: synthetic bean fragment {fragment!r} not found in catalog")
                continue
            path, name, roaster = row
            sessions.append({
                "date": f"{date}T10:00:00.000Z",
                "beanName": name,
                "roasterName": roaster,
                "beanUrlPath": path,
                "brewingNotes": note,
                "selectedNotes": [],
                "basics": {"sweetness": "High", "acidity": "Balanced", "bitterness": "None"},
                "mouthfeel": {"body": "Medium/Silky", "texture": "Crisp/Clean", "finish": "Medium"},
            })
    finally:
        conn.close()
    return sessions


# ---------------------------------------------------------------------------
# Step 5 — recipe generation with the production Gemini agent
# ---------------------------------------------------------------------------


def build_recipe_request(args, bean: dict, for_this_bean: list[str], for_other_beans: list[str]) -> BrewRecipeRequest:
    return BrewRecipeRequest(
        bean_name=bean["bean_name"],
        roaster_name=bean["roaster"],
        process=bean.get("process"),
        variety=bean.get("variety"),
        roast_level=None,
        roast_profile="Filter",
        description=bean.get("description"),
        tasting_notes=bean.get("tasting_notes") or [],
        personal_notes=None,
        additional_guidance=args.guidance,
        previous_brewing_notes={
            "for_this_bean": for_this_bean,
            "for_other_beans": for_other_beans,
        },
        parameters={
            "dose_g": args.dose,
            "brewer": args.brewer,
            "grinder": args.grinder,
        },
    )


def format_prompt(req: BrewRecipeRequest, history_aware_ratio: bool = False) -> str:
    """Same prompt shape as the /v1/brew-assistant/recipe endpoint.

    ``history_aware_ratio`` replaces the hardcoded "normally 1:15-1:17" ratio
    line with one that yields to the user's demonstrated ratio — the hardcoded
    line was observed to pin the ratio at 1:16 even when the user's history
    consistently uses ~1:13.
    """
    ratio_line = (
        "Decide the optimal ratio. IMPORTANT: if the user's historical brewing "
        "notes below consistently use a different ratio, follow the user's "
        "demonstrated ratio instead of the 1:15-1:17 default."
        if history_aware_ratio
        else "Decide the optimal ratio based on the coffee parameters (normally between 1:15 and 1:17)"
    )
    def _join(notes: list[str], empty: str) -> str:
        return "\n".join(f"- {n}" for n in notes) if notes else empty

    return f"""
    Please generate a custom brewing recipe for:
    BEAN: {req.bean_name}
    ROASTER: {req.roaster_name}
    VARIETY: {req.variety or 'Not Specified'}
    PROCESS: {req.process or 'Not Specified'}
    ROAST LEVEL: {req.roast_level or 'Not Specified'}
    ROAST PROFILE: {req.roast_profile or 'Not Specified'}
    BEAN DESCRIPTION: {req.description or 'No Bean Description'}
    TASTING NOTES: {', '.join(req.tasting_notes) if req.tasting_notes else 'None listed'}

    USER'S BREWING GUIDANCE (their preferred technique — follow it, adapted to the requested dose/device below):
    {req.additional_guidance or 'No explicit override. Default to the device parameters and your extraction theory.'}

    BREWING GEAR AND PARAMETERS:
    DRY DOSE: {req.parameters.dose_g}g
    BREW WATER RATIO: {f"1:{req.parameters.water_to_coffee_ratio}" if req.parameters.water_to_coffee_ratio else ratio_line}
    BREWER MODEL: {req.parameters.brewer}
    GRINDER MODEL: {req.parameters.grinder}

    PREVIOUS BARISTA PERSONAL EXPERIENCE / TASTING NOTES:
    {req.personal_notes or 'No previous personal notes logged for this coffee.'}

    HISTORICAL BREWING NOTES FOR THIS SAME BEAN (highest-signal personal context):
    {_join(req.previous_brewing_notes.for_this_bean, "No past brewing notes for THIS bean logged.")}

    HISTORICAL BREWING NOTES FROM OTHER BEANS (general style / preferences only — do NOT let these override the current bean's process / origin / roast signals):
    {_join(req.previous_brewing_notes.for_other_beans, "No brewing notes from other beans logged.")}
    """


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


async def run(args) -> None:
    if args.synthetic_style:
        sessions = build_synthetic_sessions()
        print(f"SYNTHETIC user: {len(sessions)} sessions with unconventional style "
              f"(80C main, 60C cold bloom, short ratios) on real catalog beans")
    else:
        sessions = load_sessions(args.db, args.user_email)
        print(f"Loaded {len(sessions)} sessions with notes for {args.user_email}")

    if args.load_custom_bean:
        bean = load_custom_bean(args.db, args.user_email, args.bean)
        if bean:
            org = (bean.get("origins") or [{}])[0]
            args.process = org.get("process")
            args.variety = org.get("variety")
            args.origin = ", ".join(
                x for x in (org.get("country_full_name"), org.get("region")) if x
            )
            args.tasting_notes = ",".join(bean.get("tasting_notes") or [])
            args.roaster = bean.get("roaster") or args.roaster
            print(f"Loaded custom-bean profile: process={args.process!r} "
                  f"variety={args.variety!r} origin={args.origin!r}")
        else:
            print(f"warning: no custom bean named {args.bean!r} found; using CLI flags")

    # Holdout: exclude the most recent session for the target bean.
    # --holdout-last additionally drops every session dated after the holdout,
    # simulating what history existed at the moment of that brew (no leakage).
    target_hits = [d for d in sessions if is_same_bean(d, args.bean)]
    holdout = None
    if args.holdout_date:
        holdout = next((d for d in target_hits if (d.get("date") or "").startswith(args.holdout_date)), None)
        if holdout is None:
            print(f"error: no session for {args.bean!r} on {args.holdout_date}")
            sys.exit(2)
    elif args.exclude_last_session or args.holdout_last:
        if target_hits:
            holdout = target_hits[-1]
    if holdout is not None:
        sessions = [d for d in sessions if d is not holdout]
        cutoff = (holdout.get("date") or "")[:10]
        before = len(sessions)
        sessions = [d for d in sessions if (d.get("date") or "")[:10] <= cutoff]
        print(f"Temporal filter: kept {len(sessions)}/{before} sessions dated <= {cutoff}")
        print(f"Holdout (excluded from context): {holdout.get('date')} — \"{(holdout.get('brewingNotes') or '').strip()}\"")

    # Sparse-history simulation: keep only the N most recent sessions, i.e.
    # what the pipeline sees for a brand-new (N=0) or young (N=2) account.
    if args.limit_history is not None:
        before = len(sessions)
        sessions = sessions[-args.limit_history:]
        print(f"History limit: kept {len(sessions)}/{before} most recent sessions (new-user simulation)")

    # Bean profile: --load-custom-bean takes precedence; otherwise resolve the
    # target bean's process/variety/origin from the catalog via the holdout's
    # (or any session's) beanUrlPath.
    bean_meta = load_bean_metadata(args.db, args.user_email)
    if not args.load_custom_bean:
        probe = holdout or next((d for d in sessions if is_same_bean(d, args.bean)), None)
        path = (probe or {}).get("beanUrlPath") or ""
        meta = bean_meta.get(path) or {}
        if meta.get("process") or meta.get("origin"):
            args.process = meta.get("process")
            args.variety = meta.get("variety")
            args.origin = meta.get("origin")
            args.tasting_notes = ",".join(meta.get("tasting_notes") or [])
            if probe and probe.get("roasterName"):
                args.roaster = probe["roasterName"]
            print(f"Catalog bean profile via {path}: process={args.process!r} "
                  f"variety={args.variety!r} origin={args.origin!r}")
        else:
            print(f"warning: no catalog/custom profile found for {args.bean!r}; using CLI flags")

    same_bean = [d for d in sessions if is_same_bean(d, args.bean)]
    matched = sum(1 for d in sessions if (d.get("beanUrlPath") or "") in bean_meta)
    print(f"Bean catalog metadata: {matched}/{len(sessions)} sessions enriched (process/variety/origin)")
    bean_state = {
        "bean_name": args.bean,
        "roaster": args.roaster,
        "process": args.process,
        "variety": args.variety,
        "origin": args.origin,
        "tasting_notes": [t.strip() for t in args.tasting_notes.split(",") if t.strip()],
        "roast_profile": args.roast_profile,
        "requested_brewer": args.brewer,
        "requested_grinder": args.grinder,
        "requested_dose_g": args.dose,
        "request_format_notes": args.guidance,
    }

    # Deterministic pre-filter: pure-impression notes can't inform a recipe.
    candidates = [d for d in sessions if d not in same_bean and _BREW_PARAM_RE.search(d.get("brewingNotes") or "")]
    dropped_prefilter = [d for d in sessions if d not in same_bean and d not in candidates]
    print(f"Pre-filter: {len(same_bean)} same-bean (bypass Jev), {len(candidates)} candidates, {len(dropped_prefilter)} dropped (no brew parameters)")

    # Device detector: recall floor for rare methods, no-op for daily drivers.
    req_family = detect_device(args.brewer or "")
    device_match = ([d for d in candidates if detect_device(d.get("brewingNotes") or "") == req_family]
                    if req_family else [])
    rare_device = bool(req_family) and len(device_match) <= args.device_floor_max
    print(f"Device detector: requested family {req_family!r}; {len(device_match)} same-device "
          f"candidates -> floor {'ON' if rare_device else 'OFF'} (max {args.device_floor_max})")

    t0 = time.monotonic()
    judged: list[tuple[dict, SessionJudgment]] = []

    def fmt(d: dict) -> str:
        return format_session(
            d,
            bean_meta.get(d.get("beanUrlPath") or ""),
            device=detect_device(d.get("brewingNotes") or ""),
            iced=detect_iced(d.get("brewingNotes") or ""),
        )

    if args.no_jev:
        # Baseline: current behavior — everything goes in, unranked.
        same_bean_fmt = [fmt(d) for d in same_bean]
        all_other = [fmt(d) for d in candidates]
        ranked = []
    else:
        judged = await judge_sessions(candidates, bean_state, bean_meta, concurrency=args.concurrency)
        kept_pairs = apply_policy(
            judged, args.top_n, {id(d) for d in device_match}, rare_device
        )
        ranked = sorted(
            judged,
            key=lambda dj: (
                dj[1].relevance, int(dj[1].transferability), dj[1].dialing_signal,
                dj[0].get("date") or "",
            ),
            reverse=True,
        )
        same_bean_fmt = [fmt(d) for d in same_bean]
        all_other = [fmt(d) for d, _ in kept_pairs]
        elapsed = time.monotonic() - t0
        if judged:
            rels = [j.relevance for _, j in judged]
            print(f"Jev: {len(judged)} sessions judged in {elapsed:.1f}s "
                  f"({len(judged)/max(elapsed, 1e-9):.1f}/s); "
                  f"relevance min/median/max: {min(rels):.2f}/{statistics.median(rels):.2f}/{max(rels):.2f}")
        else:
            print(f"Jev: no candidates to judge ({elapsed:.1f}s) — skipping fan-out entirely "
                  "is the correct new-user behavior: zero cost, theory-driven recipe")

    kept_ids = {id(d) for d, _ in (kept_pairs if not args.no_jev else [])}
    device_ids = {id(d) for d in device_match}
    print("\n=== JUDGMENTS (candidates, ranked by relevance) ===")
    for d, j in ranked:
        flag = "DEV* " if (not args.no_jev and id(d) in device_ids and id(d) in kept_ids) else \
               ("KEEP " if (args.no_jev or id(d) in kept_ids) else "drop ")
        print(f"{flag} rel={j.relevance:.2f} t={int(j.transferability)} dial={j.dialing_signal:.2f} "
              f"mode={j.same_extraction_mode:.2f} "
              f"reason={j.match_reason:<24} | {session_label(d)[:38]:<38} | "
              f"\"{(d.get('brewingNotes') or '')[:60].replace(chr(10), ' ')}\"")

    # Sweep (top_n × prompt_variant): same judgments, only the cut/prompt differ.
    top_ns = [int(x) for x in args.top_n_list.split(",")] if args.top_n_list else [args.top_n]
    variants = [v for v in args.prompt_variants.split(",") if v]
    for top_n in top_ns:
        kept_other = all_other[:top_n]
        ctx_chars = sum(len(s) for s in kept_other)
        # Richness check: enough explicit temperature data points in the
        # curated context -> strip theory temps so history drives the choice.
        n_temp_notes = count_temp_notes(same_bean_fmt + kept_other)
        temp_rich = n_temp_notes >= args.rich_history_min
        print(f"\n=== top_n={top_n}: {len(kept_other)} other-bean notes, ~{ctx_chars // 4} tokens "
              f"(dump-all baseline would ship {sum(len(fmt(d)) for d in sessions) // 4}) ===")
        print(f"Temp policy: {n_temp_notes} notes carry explicit temps "
              f"(min {args.rich_history_min}) -> theory temps "
              f"{'OFF' if temp_rich else 'ON'}")
        for variant in variants:
            recipe_req = build_recipe_request(args, bean_state, same_bean_fmt, kept_other)
            if args.no_recipe:
                print(f"[{variant}] (--no-recipe: skipping generation)")
                continue
            if args.dump_prompt:
                print(f"\n=== FULL PROMPT [{variant}, top_n={top_n}] ===")
                print("--- SYSTEM PROMPT ---")
                print(build_system_prompt(PROMPT_VARIANTS[variant](), drop_theory_temps=temp_rich))
                print("--- USER PROMPT ---")
                print(format_prompt(recipe_req, history_aware_ratio=args.history_aware_ratio))
                continue
            drop_temps = temp_rich and args.temp_policy != "never"
            base_prompt = PROMPT_VARIANTS[variant]()
            if args.temp_policy == "always":
                drop_temps = True
            system_prompt = build_system_prompt(base_prompt, drop_temps)
            tag = f"{variant}, top_n={top_n}" + (", theory-temps-off" if drop_temps else "")
            agent = Agent(
                "google:gemini-3.5-flash",
                output_type=BrewRecipeResponse,
                system_prompt=system_prompt,
                model_settings=GoogleModelSettings(google_thinking_config={"thinking_budget": 0}),
            )
            result = await agent.run(format_prompt(recipe_req, history_aware_ratio=args.history_aware_ratio))
            r = result.output
            print(f"\n--- recipe [{tag}] ---")
            print(f"summary: {r.concise_brewing_summary}")
            print(f"params:  dose {r.parameters.coffee_dose_g}g | ratio {r.parameters.water_ratio} "
                  f"| grind {r.parameters.grind_size_recommendation} | temp {r.parameters.water_temp_c} "
                  f"| paper {r.parameters.filter_paper}")
            print(f"intro:   {r.introduction}")
            print(r.model_dump_json(indent=2))

    if holdout:
        print("\n=== HOLDOUT (the user's actual last session for this bean) ===")
        print(f"\"{(holdout.get('brewingNotes') or '').strip()}\"")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", type=Path, default=DB_DEFAULT)
    p.add_argument("--user-email", required=True, help="Email of the user account whose history to load.")
    p.add_argument("--bean", required=True)
    p.add_argument("--roaster", default="Unknown Roaster")
    p.add_argument("--tasting-notes", default="")
    p.add_argument("--process", default=None)
    p.add_argument("--variety", default=None)
    p.add_argument("--origin", default=None)
    p.add_argument("--roast-profile", default="Filter")
    p.add_argument("--load-custom-bean", action="store_true",
                   help="Load process/variety/origin/notes for --bean from "
                        "custom_beans in the DB instead of CLI flags.")
    p.add_argument("--dose", type=float, default=15.0)
    p.add_argument("--brewer", default="Baby Orea")
    p.add_argument("--grinder", default="1Zpresso ZP6")
    p.add_argument("--top-n", type=int, default=10)
    p.add_argument("--top-n-list", default=None,
                   help="Comma-separated top-N values to sweep with a single Jev pass "
                        "(e.g. '10,25,45'). Overrides --top-n.")
    p.add_argument("--prompt-variants", default="current",
                   help="Comma-separated prompt variants to sweep: 'current', 'improved'.")
    p.add_argument("--rich-history-min", type=int, default=5,
                   help="Number of curated notes carrying explicit temperatures needed "
                        "to strip theory temp ranges from the prompt (0 = never strip).")
    p.add_argument("--temp-policy", choices=["auto", "always", "never"], default="never",
                   help="'auto' strips theory temps when history is rich enough. "
                        "Holdout testing showed 'never' (keep theory temps as a "
                        "corrective prior alongside history) is best for this user.")
    p.add_argument("--threshold", type=float, default=0.5,
                   help="Minimum relevance probability to keep a session.")
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--exclude-last-session", action="store_true",
                   help="Hold out the most recent session for the target bean.")
    p.add_argument("--holdout-last", action="store_true",
                   help="Hold out the most recent session for the target bean AND "
                        "drop all sessions dated after it (temporal leakage guard). "
                        "Also resolves the bean profile from the catalog.")
    p.add_argument("--holdout-date", default=None,
                   help="Hold out the target bean's session on this date (YYYY-MM-DD) "
                        "instead of its last one; temporal filter still applies.")
    p.add_argument("--guidance", default=None,
                   help="additional_guidance for the recipe request (e.g. 'iced pour-over').")
    p.add_argument("--limit-history", type=int, default=None,
                   help="Keep only the N most recent sessions after holdout filtering "
                        "(0 = brand-new user; 2 = young account).")
    p.add_argument("--synthetic-style", action="store_true",
                   help="Replace the user's history with a synthetic one written in "
                        "an unconventional but consistent style (80C main, 60C cold "
                        "bloom, short ratios) on real catalog beans — tests whether "
                        "the assistant learns a preference that contradicts theory.")
    p.add_argument("--history-aware-ratio", action="store_true",
                   help="Replace the hardcoded 'normally 1:15-1:17' ratio line with "
                        "one that yields to the user's demonstrated ratio.")
    p.add_argument("--device-floor-max", type=int, default=3,
                   help="Same-device sessions are force-kept only when their "
                        "count is at most this (rare methods); otherwise the "
                        "device is the user's daily driver and ranking is "
                        "pure relevance.")
    p.add_argument("--no-jev", action="store_true",
                   help="Baseline: ship every session like the current frontend does.")
    p.add_argument("--no-recipe", action="store_true",
                   help="Skip Gemini recipe generation; only run/report the Jev judgments.")
    p.add_argument("--dump-prompt", action="store_true",
                   help="Print the exact system + user prompt instead of calling Gemini.")
    args = p.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
