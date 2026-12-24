"""Server-side brew-context curation for the brew assistant.

The frontend historically partitioned the user's past tasting sessions into
``for_this_bean`` / ``for_other_beans`` buckets and shipped every session
verbatim. This module implements the Jev brew-context pipeline validated in
``scripts/jev_brew_context_prototype.py`` (see
``openwiki/ai/jev-brew-context-experiment.md``):

1. **Deterministic pre-filter** (code owns exact lookups): sessions for the
   SAME bean bypass Jev entirely (highest signal, cheap); sessions whose note
   contains no brew parameters (gear/clicks/temps/pours) are dropped by
   regex — pure tasting impressions can't inform a recipe.
2. **Device detector** (deterministic, high precision, recall-floor only):
   maps a note's brewer mentions to an enumerable device family. Its verdict
   is ONLY used to guarantee rare same-device sessions are never dropped
   (policy floor) and to tag formatted lines. It never classifies extraction
   mode — that is a Jev question.
3. **Jev fan-out** over the remaining candidates: one small TypeSafe Jev
   request per session, independent questions over the same state:
   ``relevance`` (Noul), ``match_reason`` (Choice), ``dialing_signal``
   (Noul), ``transferability`` (Score), ``same_extraction_mode`` (Noul).
   Skipped entirely when fewer than ``JEV_MIN_CANDIDATES`` candidates remain
   (new-user degenerate case: zero requests, zero cost — F8) or when
   ``TYPESAFE_API_KEY`` is not configured.
4. **Policy in code**: rare same-device sessions are ALWAYS kept (floor);
   ranking is relevance → transferability → dialing signal, with Jev's
   semantic ``same_extraction_mode`` influencing ORDER ONLY when the device
   floor is active. The ``for_other_beans`` bucket is capped at ``TOP_N``.
5. **Formatting with catalog enrichment**: sessions are rendered into the
   compact line format the recipe agent expects, with process/variety/
   origin/roast metadata restored from the DuckDB catalog
   (``coffee_beans_with_origin``) — the frontend can only include this when
   the session still carries ``beanData``, so past sessions of catalog beans
   were previously shipped without the metadata the extraction-theory
   section keys on.

The recipe composer stays Gemini; Jev only curates context. The pure
per-session formatting / pre-filter / policy helpers are deterministic and
unit-testable without network access.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import statistics
import time
from collections import OrderedDict
from collections.abc import Iterable
from enum import IntEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent, UseEnumMemberDocstrings
from pydantic_ai.models.typesafe import TypeSafeModelSettings

from kissaten.api import db

logger = logging.getLogger(__name__)

# --- Policy constants (validated by the prototype's sweep experiments) ------

#: Cap on the ``for_other_beans`` bucket — value-per-token stays flat while
#: history size grows (top-N ranking by Jev relevance).
TOP_N = 10

#: Below this many pre-filtered candidates the Jev fan-out is skipped and the
#: (at most TOP_N) candidates ship unjudged: the new-user/sparse-history
#: degenerate case costs zero extra latency (F8).
JEV_MIN_CANDIDATES = 3

#: Rare same-device sessions (count <= this) are force-kept by the device
#: floor; above it the device is the user's daily driver and ranking is pure
#: relevance.
DEVICE_FLOOR_MAX = 3

#: Minimum number of curated history notes required before the system prompt's
#: PERSONAL HISTORY ANALYSIS section ships — the model is never asked to
#: "derive the user's ranges" from one or two brews (F8).
CURATED_HISTORY_MIN_NOTES = 3

#: Jev fan-out concurrency (one small request per candidate session).
JEV_CONCURRENCY = 8

#: Wall-clock budget for the Jev relevance fan-out; on timeout, curation falls
#: back to recency order rather than letting the HTTP request time out.
JEV_TIMEOUT_SECONDS = float(os.getenv("KISSATEN_BREW_JEV_TIMEOUT_SECONDS", "25.0"))

# ---------------------------------------------------------------------------
# Raw session model (what the frontend sends)
# ---------------------------------------------------------------------------


class TastingSessionContext(BaseModel):
    """One past tasting session, as stored client-side (Dexie).

    Field names mirror the frontend's camelCase ``TastingSession`` shape so
    the raw sessions can be shipped without transformation.
    """

    model_config = ConfigDict(populate_by_name=True)

    date: str | None = Field(default=None, description="Session date (ISO string).")
    name: str | None = Field(default=None, description="Optional custom session name.")
    brewing_notes: str | None = Field(
        default=None,
        alias="brewingNotes",
        description="The user's free-text brewing notes for this session.",
    )
    selected_notes: list[str] = Field(
        default_factory=list,
        alias="selectedNotes",
        description="Tasting-note tags selected in the session.",
    )
    source_bean: str | None = Field(default=None, alias="sourceBean")
    bean_url_path: str | None = Field(default=None, alias="beanUrlPath")
    bean_name: str | None = Field(default=None, alias="beanName")
    roaster_name: str | None = Field(default=None, alias="roasterName")
    intensity: dict[str, float] = Field(default_factory=dict)
    mouthfeel: dict[str, str] = Field(default_factory=dict)
    basics: dict[str, str] = Field(default_factory=dict)

    @property
    def note(self) -> str:
        return (self.brewing_notes or "").strip()

    @property
    def bean_label(self) -> str:
        return self.bean_name or self.source_bean or self.name or "Unknown Bean"


# ---------------------------------------------------------------------------
# Deterministic pre-filter + device detector
# ---------------------------------------------------------------------------

# Words that indicate the note contains brew parameters a recipe could reuse.
BREW_PARAM_RE = re.compile(
    r"\b(clicks?|setting|\d+\s?C\b|°C|temp|bloom|pours?\b|pour\b|ratio|dripper"
    r"|v60|orea|origami|kalita|aeropress|espresso|lever|robot|flair|grind"
    r"|fine[r]?|coars[e]?|course[r]?|\d+\s?g\b|bars?|pre-?infusion|doses?|"
    r"minutes|mins?|:\d\d)\b",
    re.IGNORECASE,
)

_ICE_RE = re.compile(r"\biced\b|\bover\s+ice\b|\bice\b", re.IGNORECASE)

_TEMP_NOTE_RE = re.compile(r"\b\d{2}\s*°?C\b", re.IGNORECASE)


def has_brew_parameters(note: str) -> bool:
    return bool(BREW_PARAM_RE.search(note))


def count_temp_notes(notes: list[str]) -> int:
    return sum(1 for n in notes if _TEMP_NOTE_RE.search(n))


def is_same_bean(session: TastingSessionContext, bean_name: str) -> bool:
    """Same-bean match, mirroring the frontend's name+roaster fallback logic."""
    t_name = (session.bean_name or session.source_bean or "").strip().lower()
    if not t_name or not bean_name:
        return False
    return bean_name.lower() in t_name or t_name in bean_name.lower()


DEVICE_ALIASES: list[tuple[str, str]] = [  # (pattern, canonical family) — first match wins
    (r"caf[eé]lat\s+robot|\brobot\b", "cafela_robot"),
    (r"aero\s?press", "aeropress"),
    (r"\borea\b|\bbaby\s?o(rea|1)?\b", "orea"),
    (r"\bv60\b", "v60"),
    (r"relax\s+fruit", "relax_fruit"),
    (r"\bkalita\b", "kalita"),
    (r"\bchemex\b", "chemex"),
    (r"\bespresso\b|\bflair\b", "espresso"),
]


def detect_device(text: str) -> str | None:
    for pattern, family in DEVICE_ALIASES:
        if re.search(pattern, text, re.IGNORECASE):
            return family
    return None


def detect_iced(text: str) -> bool:
    return bool(_ICE_RE.search(text))


# ---------------------------------------------------------------------------
# Catalog metadata enrichment (read-only DuckDB lookup with TTL cache)
# ---------------------------------------------------------------------------

_CATALOG_TTL_SECONDS = 3600.0
_CATALOG_PATH_CACHE_MAX = 512
_catalog_cache: dict[str, dict] | None = None
_catalog_cache_at: float = 0.0
_path_catalog_cache: OrderedDict[str, tuple[float, dict | None]] = OrderedDict()


def _row_to_catalog_meta(row: tuple) -> tuple[str, dict]:
    path, process, process_common, variety, country, region, roast, notes, producer = row
    return path, {
        "process": process,
        "process_common_name": process_common,
        "variety": variety,
        "origin": ", ".join(x for x in (country, region) if x) or None,
        "roast_level": roast,
        "tasting_notes": notes,
        "producer": producer,
    }


def _load_catalog_metadata(conn) -> dict[str, dict]:
    """bean_url_path -> process/variety/origin/roast/tasting-notes metadata."""
    try:
        rows = conn.execute(
            """
            SELECT bean_url_path, process, process_common_name, variety,
                   country_full_name, region, roast_level, tasting_notes, producer
            FROM coffee_beans_with_origin
            WHERE bean_url_path IS NOT NULL
            """
        ).fetchall()
    except Exception as e:  # pragma: no cover - depends on DB state
        logger.warning("Brew-context catalog metadata unavailable: %s", e)
        return {}
    return dict(_row_to_catalog_meta(r) for r in rows)


def _load_catalog_metadata_for_paths(conn, url_paths: list[str]) -> dict[str, dict]:
    """Load catalog metadata for only the requested ``bean_url_path`` values.

    Uses a dedicated read-only cursor when available so this can safely run in
    a worker thread via ``asyncio.to_thread`` without contending with queries
    on the main connection.
    """
    if not url_paths:
        return {}
    placeholders = ", ".join(["?"] * len(url_paths))
    query = f"""
        SELECT bean_url_path, process, process_common_name, variety,
               country_full_name, region, roast_level, tasting_notes, producer
        FROM coffee_beans_with_origin
        WHERE bean_url_path IN ({placeholders})
    """
    cur = conn.cursor() if hasattr(conn, "cursor") else conn
    close_cur = cur is not conn
    try:
        rows = cur.execute(query, url_paths).fetchall()
    except Exception as e:  # pragma: no cover - depends on DB state
        logger.warning("Brew-context catalog metadata unavailable: %s", e)
        return {}
    finally:
        if close_cur:
            try:
                cur.close()
            except Exception:
                pass
    return dict(_row_to_catalog_meta(r) for r in rows)


def get_catalog_metadata_for_paths(url_paths: Iterable[str]) -> dict[str, dict]:
    """Bounded per-path TTL cache for catalog enrichment (never loads all beans)."""
    unique_paths = [p for p in dict.fromkeys(url_paths) if p]
    if not unique_paths:
        return {}

    now = time.monotonic()
    result: dict[str, dict] = {}
    missing: list[str] = []

    for path in unique_paths:
        cached = _path_catalog_cache.get(path)
        if cached is not None:
            expires_at, meta = cached
            if now < expires_at:
                _path_catalog_cache.move_to_end(path)
                if meta is not None:
                    result[path] = meta
                continue
            del _path_catalog_cache[path]
        missing.append(path)

    if missing:
        loaded = _load_catalog_metadata_for_paths(db.conn, missing)
        expires_at = now + _CATALOG_TTL_SECONDS
        for path in missing:
            meta = loaded.get(path)
            while len(_path_catalog_cache) >= _CATALOG_PATH_CACHE_MAX:
                _path_catalog_cache.popitem(last=False)
            _path_catalog_cache[path] = (expires_at, meta)
            if meta is not None:
                result[path] = meta

    return result


def get_catalog_metadata() -> dict[str, dict]:
    """Cached catalog lookup from the shared read-only API connection."""
    global _catalog_cache, _catalog_cache_at
    now = time.monotonic()
    if _catalog_cache is None or now - _catalog_cache_at > _CATALOG_TTL_SECONDS:
        _catalog_cache = _load_catalog_metadata(db.conn)
        _catalog_cache_at = now
    return _catalog_cache


def reset_catalog_cache() -> None:
    """Test helper: drop the cached catalog metadata."""
    global _catalog_cache, _catalog_cache_at
    _catalog_cache = None
    _catalog_cache_at = 0.0
    _path_catalog_cache.clear()


# ---------------------------------------------------------------------------
# Formatting (the payload the recipe agent sees)
# ---------------------------------------------------------------------------


def format_session(
    session: TastingSessionContext,
    meta: dict | None = None,
    device: str | None = None,
    iced: bool = False,
) -> str:
    """Compact line-format of one session.

    ``meta`` is the bean-catalog metadata (process/variety/origin/roast) for
    the session's bean. The production frontend's formatTastingForAI includes
    this via ``beanData`` when available; most sessions lack it, so we restore
    it from the catalog — without it the recipe agent cannot apply its
    process/variety extraction theory to past sessions.
    ``device`` is the deterministic detector's family tag — a recall-floor
    token, never an extraction-mode verdict — shown as a bracket prefix so
    the recipe model can group methods at a glance.
    """
    tag = "|".join(x for x in (device, "iced" if iced else None) if x)
    prefix = f"[{tag}] " if tag else ""
    parts = [
        f"{prefix}On {(session.date or '')[:10]}, brewed {session.bean_label}"
        f" by {session.roaster_name or 'Unknown Roaster'}"
    ]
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
    basics = {k: v for k, v in (session.basics or {}).items() if v}
    mouthfeel = {k: v for k, v in (session.mouthfeel or {}).items() if v}
    intensity = {k: v for k, v in (session.intensity or {}).items() if isinstance(v, (int, float))}
    if basics:
        profile.append("Basics(" + ", ".join(f"{k}: {v}" for k, v in basics.items()) + ")")
    if mouthfeel:
        profile.append("Mouthfeel(" + ", ".join(f"{k}: {v}" for k, v in mouthfeel.items()) + ")")
    if intensity:
        profile.append(
            "Intensity("
            + ", ".join(
                f"{k}: {int(v) if isinstance(v, float) and v.is_integer() else v}" for k, v in intensity.items()
            )
            + ")"
        )
    if session.selected_notes:
        profile.append("Flavor Notes: " + ", ".join(session.selected_notes))
    if profile:
        parts.append(f" [Profile: {' | '.join(profile)}]")
    parts.append(f' -> Note: "{session.note}"')
    return "".join(parts)


# ---------------------------------------------------------------------------
# Jev judgment model (one small request per candidate session)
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
    """Overlaps only in equipment or generic habit; the coffee style is unrelated to `current_bean.process`."""
    partially = 3
    """One meaningful overlap: EITHER the same brewer/grinder OR a related coffee character (neighbouring process
    or some shared flavour notes), not both."""
    mostly = 4
    """Same brewer/grinder AND a related coffee character (e.g. other manipulated/fermented-process lots, or
    matching fruit/floral notes)."""
    directly = 5
    """Same bean or same producer, OR a near-identical coffee profile (same process family and flavour notes)
    brewed on the same gear."""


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


def _judgment_state(session: TastingSessionContext, bean_state: dict, catalog: dict[str, dict]) -> str:
    catalog_meta = catalog.get(session.bean_url_path or "", {})
    state = {
        "current_bean": bean_state,
        "candidate_session": {
            "date": (session.date or "")[:10],
            "bean_name": session.bean_label,
            "roaster": session.roaster_name or "Unknown Roaster",
            "bean_process": catalog_meta.get("process"),
            "bean_process_common_name": catalog_meta.get("process_common_name"),
            "bean_variety": catalog_meta.get("variety"),
            "bean_origin": catalog_meta.get("origin"),
            "bean_roast_level": catalog_meta.get("roast_level"),
            "bean_tasting_notes": catalog_meta.get("tasting_notes"),
            "brewing_note": session.note,
            "device": detect_device(session.note),
            "iced": detect_iced(session.note),
            "flavor_notes": session.selected_notes or [],
            "basics": {k: v for k, v in (session.basics or {}).items() if v},
            "mouthfeel": {k: v for k, v in (session.mouthfeel or {}).items() if v},
        },
    }
    return json.dumps(state, ensure_ascii=False)


_jev_agent: Agent | None = None


def _get_jev_agent() -> Agent:
    """Lazily construct and reuse a single Jev Agent (and its HTTP client pool)."""
    global _jev_agent
    if _jev_agent is None:
        _jev_agent = Agent(
            "typesafe:jev-latest",
            output_type=SessionJudgment,
            instructions=JUDGMENT_INSTRUCTIONS,
            model_settings=TypeSafeModelSettings(decision_boolean_threshold=0.5),
        )
    return _jev_agent


async def judge_sessions(
    candidates: list[TastingSessionContext],
    bean_state: dict,
    catalog: dict[str, dict],
    concurrency: int = JEV_CONCURRENCY,
) -> list[tuple[TastingSessionContext, SessionJudgment]]:
    """Fan out one independent Jev judgment per candidate session."""
    agent = _get_jev_agent()
    sem = asyncio.Semaphore(concurrency)

    async def one(session: TastingSessionContext) -> tuple[TastingSessionContext, SessionJudgment]:
        async with sem:
            result = await agent.run(_judgment_state(session, bean_state, catalog))
        return session, result.output

    return list(await asyncio.gather(*(one(s) for s in candidates)))


# ---------------------------------------------------------------------------
# Policy in code
# ---------------------------------------------------------------------------


def apply_policy(
    judged: list[tuple[TastingSessionContext, SessionJudgment]],
    top_n: int,
    device_match_ids: set[int],
    rare_device: bool,
) -> list[TastingSessionContext]:
    """Code owns the policy. Device detector = recall floor, Jev = semantics.

    Rare same-device sessions (count <= ``DEVICE_FLOOR_MAX``) are ALWAYS kept —
    the detector guarantees a rare-method session is never dropped even when
    Jev's bean-similarity-dominated relevance undervalues it. When the device
    is common in history (e.g. requesting the user's daily driver), there is
    no floor and ranking is pure relevance.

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
        dj[0].date or "",
    )
    rel_key = lambda dj: (  # noqa: E731
        dj[1].relevance,
        int(dj[1].transferability),
        dj[1].dialing_signal,
        dj[0].date or "",
    )
    if rare_device:
        forced = sorted((dj for dj in judged if id(dj[0]) in device_match_ids), key=mode_key, reverse=True)
        rest = sorted((dj for dj in judged if id(dj[0]) not in device_match_ids), key=mode_key, reverse=True)
        forced = forced[:top_n]
        return [s for s, _ in forced] + [s for s, _ in rest[: max(0, top_n - len(forced))]]
    return [s for s, _ in sorted(judged, key=rel_key, reverse=True)[:top_n]]


def relevance_stats(judged: list[tuple[TastingSessionContext, SessionJudgment]]) -> tuple[float, float, float] | None:
    """min/median/max relevance across judgments (for logs)."""
    if not judged:
        return None
    rels = [j.relevance for _, j in judged]
    return min(rels), statistics.median(rels), max(rels)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


class CuratedHistory(BaseModel):
    """The curated context shipped to the recipe agent (plus debug stats)."""

    for_this_bean: list[str] = Field(default_factory=list)
    for_other_beans: list[str] = Field(default_factory=list)
    total_sessions: int = 0
    same_bean_sessions: int = 0
    candidates: int = 0
    dropped_no_params: int = 0
    judged: int = 0
    jev_used: bool = False
    rare_device_floor: bool = False
    elapsed_s: float = 0.0


def resolve_origin(
    request: BaseModel,
    catalog: dict[str, dict] | None = None,
) -> tuple[str | None, str | None]:
    """(origin, producer) — catalog enrichment wins for catalog beans,
    request fields fill in for custom beans (no catalog entry)."""
    url_path = getattr(request, "bean_url_path", None)
    if url_path:
        lookup = catalog if catalog is not None else get_catalog_metadata()
        meta = lookup.get(url_path, {})
    else:
        meta = {}
    req_origin = getattr(request, "origin", None)
    req_region = getattr(request, "origin_region", None)
    origin = meta.get("origin") or (", ".join(x for x in [req_origin, req_region] if x) or None)
    return origin, meta.get("producer") or getattr(request, "producer", None)


def build_bean_state(
    bean_name: str,
    roaster_name: str,
    request: BaseModel,
    catalog: dict[str, dict] | None = None,
) -> dict:
    """``current_bean`` state for Jev, from the request + catalog enrichment."""
    url_path = getattr(request, "bean_url_path", None)
    if url_path:
        lookup = catalog if catalog is not None else get_catalog_metadata()
        meta = lookup.get(url_path, {})
    else:
        meta = {}
    tasting_notes = getattr(request, "tasting_notes", None) or meta.get("tasting_notes") or []
    if isinstance(tasting_notes, str):
        tasting_notes = [t.strip() for t in tasting_notes.split(",") if t.strip()]
    origin, producer = resolve_origin(request, catalog=catalog)
    return {
        "bean_name": bean_name,
        "roaster": roaster_name,
        "process": getattr(request, "process", None),
        "variety": getattr(request, "variety", None),
        "origin": origin,
        "producer": producer,
        "tasting_notes": tasting_notes,
        "roast_profile": getattr(request, "roast_profile", None),
        "requested_brewer": request.parameters.brewer,
        "requested_grinder": request.parameters.grinder,
        "requested_dose_g": request.parameters.dose_g,
        "request_format_notes": getattr(request, "additional_guidance", None),
    }


async def curate_brew_context(
    sessions: list[TastingSessionContext],
    bean_name: str,
    roaster_name: str,
    request: BaseModel,
    top_n: int = TOP_N,
) -> CuratedHistory:
    """Run the full pre-filter -> Jev -> policy pipeline over raw sessions.

    Deterministic behavior when Jev is unavailable (no ``TYPESAFE_API_KEY``):
    the pre-filtered candidates ship capped at ``top_n`` ordered by recency —
    strictly better than the old dump-everything, and never slower.
    """
    t0 = time.monotonic()
    needed_paths = [
        p
        for p in [getattr(request, "bean_url_path", None), *(s.bean_url_path for s in sessions)]
        if p
    ]
    catalog = await asyncio.to_thread(get_catalog_metadata_for_paths, needed_paths)
    bean_state = build_bean_state(bean_name, roaster_name, request, catalog=catalog)

    with_note = [s for s in sessions if s.note]
    same_bean = [s for s in with_note if is_same_bean(s, bean_name)]
    candidates = [s for s in with_note if s not in same_bean and has_brew_parameters(s.note)]
    dropped_no_params = len(with_note) - len(same_bean) - len(candidates)

    req_device = detect_device(request.parameters.brewer or "")
    device_match = [s for s in candidates if req_device and detect_device(s.note) == req_device]
    rare_device = bool(req_device) and len(device_match) <= DEVICE_FLOOR_MAX

    def _fmt(s: TastingSessionContext) -> str:
        return format_session(
            s,
            catalog.get(s.bean_url_path or ""),
            device=detect_device(s.note),
            iced=detect_iced(s.note),
        )

    same_bean_fmt = [_fmt(s) for s in same_bean]

    jev_used = False
    judged = 0
    if len(candidates) >= JEV_MIN_CANDIDATES and os.getenv("TYPESAFE_API_KEY"):
        try:
            pairs = await asyncio.wait_for(
                judge_sessions(candidates, bean_state, catalog),
                timeout=JEV_TIMEOUT_SECONDS,
            )
            kept = apply_policy(pairs, top_n, {id(s) for s in device_match}, rare_device)
            jev_used = True
            judged = len(pairs)
        except asyncio.TimeoutError:
            logger.warning(
                "Jev brew-context fan-out timed out after %.1fs; falling back to recency order",
                JEV_TIMEOUT_SECONDS,
            )
            kept = sorted(candidates, key=lambda s: s.date or "", reverse=True)[:top_n]
        except Exception:
            logger.exception("Jev brew-context fan-out failed; falling back to recency order")
            kept = sorted(candidates, key=lambda s: s.date or "", reverse=True)[:top_n]
    else:
        kept = sorted(candidates, key=lambda s: s.date or "", reverse=True)[:top_n]

    elapsed = time.monotonic() - t0
    logger.info(
        "Brew-context curation: %d sessions (%d same-bean, %d candidates, %d dropped), jev=%s floor=%s, %.1fs",
        len(with_note),
        len(same_bean),
        len(candidates),
        dropped_no_params,
        jev_used,
        rare_device,
        elapsed,
    )
    if jev_used:
        stats = relevance_stats(pairs)  # type: ignore[possibly-undefined]
        if stats:
            logger.info("Jev relevance min/median/max: %.2f/%.2f/%.2f", *stats)

    return CuratedHistory(
        for_this_bean=same_bean_fmt,
        for_other_beans=[_fmt(s) for s in kept],
        total_sessions=len(with_note),
        same_bean_sessions=len(same_bean),
        candidates=len(candidates),
        dropped_no_params=dropped_no_params,
        judged=judged,
        jev_used=jev_used,
        rare_device_floor=rare_device,
        elapsed_s=round(elapsed, 2),
    )
