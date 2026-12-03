"""Single source of truth for podcast entity type/id normalisation.

Gemini's entity extractor is asked for one of five canonical ``entity_type``
values, but observed output drifts into headings copied from the reference
library (``COFFEE FARMS & ORGANIZATIONS``, ``COFFEE VARIETIES``,
``PROCESSING METHODS``, ...) and punctuation/placeholder junk in
``canonical_id`` (``"Unknown"``, ``"---------- [CO | cauca, CO]"``).

``podcast_tagger`` uses these helpers in Pydantic ``mode="before"`` validators so
sloppy model output is repaired instead of failing validation. ``podcast_db``
uses the same helpers when loading existing analysis files, which were written
before the extractor was constrained. Keep the mapping here so the two paths can
never disagree.
"""

from __future__ import annotations

import re

#: The five canonical entity classes the podcast search scorer understands.
CANONICAL_ENTITY_TYPES: tuple[str, ...] = ("variety", "farm", "process", "origin", "producer")

#: Deterministic sentinel for entity types that match no known branch. It is
#: deliberately *not* a canonical type, so such rows simply never earn the
#: search scorer's per-class relevance bonus.
UNKNOWN_ENTITY_TYPE = "unknown"

# Ordered, first-match-wins rules. Precedence is explicit because drift strings
# often contain several keywords (e.g. "COFFEE FARMS & ORGANIZATIONS" contains
# both "farm" and "organization"). Order: farm -> variety -> process -> origin
# -> producer.
#
# ``farm(?!er)`` intentionally excludes "farmer"/"farmers" so they fall through
# to the producer branch below. ``estate``/``organi[sz]ation`` are matched as
# substrings because drift commonly uses underscores ("coffee_farm_organization"),
# where a ``\b`` word boundary would not fire.
_ENTITY_TYPE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("farm", re.compile(r"farm(?!er)|estate|organi[sz]ation", re.IGNORECASE)),
    ("variety", re.compile(r"variet|cultivar|species", re.IGNORECASE)),
    ("process", re.compile(r"process|method|ferment|wash", re.IGNORECASE)),
    ("origin", re.compile(r"origin|countr|region|location|geograph", re.IGNORECASE)),
    ("producer", re.compile(r"producer|person|people|farmer", re.IGNORECASE)),
)

# Characters treated as leading/trailing noise on a canonical_id. Internal
# punctuation is preserved; only the edges are trimmed.
_ID_EDGE_PUNCTUATION = " \t\r\n\"'`.,;:!?/\\|_-+=*#~^&@$%()[]{}<>"

_ID_NULL_SENTINELS = {"", "unknown", "n/a", "none"}


def normalize_entity_type(value: str | None) -> str:
    """Map free-form extractor ``entity_type`` drift to a canonical class.

    Returns one of :data:`CANONICAL_ENTITY_TYPES`, or
    :data:`UNKNOWN_ENTITY_TYPE` when nothing matches. Matching is
    case-insensitive and substring-based, in the documented precedence order.
    """
    if not isinstance(value, str):
        return UNKNOWN_ENTITY_TYPE
    text = value.strip()
    if not text:
        return UNKNOWN_ENTITY_TYPE
    for canonical, pattern in _ENTITY_TYPE_RULES:
        if pattern.search(text):
            return canonical
    return UNKNOWN_ENTITY_TYPE


def normalize_canonical_id(value: str | None) -> str | None:
    """Repair placeholder/noise ``canonical_id`` values without inventing IDs.

    Rules, in order:
    1. ``None`` stays ``None``; non-strings are coerced with ``str``.
    2. Trim surrounding whitespace.
    3. Any value containing ``-----`` is placeholder junk -> ``None``.
    4. Case-insensitive ``""``/``"unknown"``/``"n/a"``/``"none"`` -> ``None``.
    5. Trim leading/trailing punctuation noise (``"Finca X."`` -> ``"Finca X"``).
    6. If trimming leaves nothing, or only a null sentinel, return ``None``.

    A real-looking ID is returned unchanged (internal punctuation preserved).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)

    text = value.strip()
    if "-----" in text:
        return None
    if text.lower() in _ID_NULL_SENTINELS:
        return None

    text = text.strip(_ID_EDGE_PUNCTUATION).strip()
    if not text or text.lower() in _ID_NULL_SENTINELS:
        return None
    return text
