"""Tests for podcast entity ``entity_type`` / ``canonical_id`` normalisation.

The Gemini extractor returns free-form strings. ``entity_normalization`` is the
single mapping shared by the Pydantic model (new analyses) and the DuckDB loader
(existing, pre-constraint analyses).
"""

import pytest
from pydantic import ValidationError

from kissaten.ai.entity_normalization import (
    CANONICAL_ENTITY_TYPES,
    UNKNOWN_ENTITY_TYPE,
    normalize_canonical_id,
    normalize_entity_type,
)
from kissaten.ai.podcast_tagger import PodcastEntity, normalise_podcast_extraction


# ---------------------------------------------------------------------------
# entity_type drift mapping
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # farm branch
        ("COFFEE FARMS & ORGANIZATIONS", "farm"),
        ("FARMS_ORGANIZATIONS", "farm"),
        ("farm_organization", "farm"),
        ("COFFEE_FARMS_AND_ORGANIZATIONS", "farm"),
        ("ORGANIZATION", "farm"),
        ("coffee estate", "farm"),
        # variety branch
        ("COFFEE VARIETIES", "variety"),
        ("coffee_variety", "variety"),
        ("COFFEE_VARIETY", "variety"),
        ("VARIETIES", "variety"),
        ("cultivar", "variety"),
        ("coffee species", "variety"),
        # process branch
        ("PROCESSING METHODS", "process"),
        ("PROCESSING METHOD", "process"),
        ("processing_method", "process"),
        ("PROCESSING", "process"),
        ("fermentation", "process"),
        ("washed", "process"),
        # origin branch
        ("COFFEE ORIGIN / COUNTRY", "origin"),
        ("COFFEE ORIGINS", "origin"),
        ("region", "origin"),
        ("location", "origin"),
        ("geographic area", "origin"),
        # producer branch
        ("COFFEE PRODUCER", "producer"),
        ("PRODUCER", "producer"),
        ("person", "producer"),
        ("people", "producer"),
        ("farmer", "producer"),
        ("farmers", "producer"),
        # already canonical values are idempotent
        ("variety", "variety"),
        ("farm", "farm"),
        ("process", "process"),
        ("origin", "origin"),
        ("producer", "producer"),
        # case/whitespace insensitivity
        ("  CoFfEe VaRiEtY  ", "variety"),
    ],
)
def test_entity_type_drift_mapping(raw, expected):
    assert normalize_entity_type(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # farm wins over process/origin when both appear
        ("farm processing", "farm"),
        ("estate origin", "farm"),
        # variety wins over process
        ("variety processing", "variety"),
        # process wins over origin
        ("process origin", "process"),
        # origin wins over producer
        ("origin producer", "origin"),
        # "farmer" is producer, never farm, despite containing "farm"
        ("coffee farmer", "producer"),
        # organization itself is farm even though it is a "producer org"
        ("producer organization", "farm"),
    ],
)
def test_entity_type_precedence(raw, expected):
    assert normalize_entity_type(raw) == expected


@pytest.mark.parametrize("raw", ["coffee stuff", "relationship", "unknown", "", "   ", None])
def test_unmappable_entity_type_returns_unknown_sentinel(raw):
    assert normalize_entity_type(raw) == UNKNOWN_ENTITY_TYPE
    assert UNKNOWN_ENTITY_TYPE not in CANONICAL_ENTITY_TYPES


def test_unmappable_entity_type_is_rejected_by_model():
    with pytest.raises(ValidationError):
        PodcastEntity(entity_type="coffee stuff", raw_name="X", canonical_id=None)


def test_drift_is_repaired_through_extraction_model():
    raw = (
        '```json\n[{"entity_type":"COFFEE FARMS & ORGANIZATIONS","raw_name":"Kerehaklu","canonical_id":"Unknown"}]\n```'
    )
    result = normalise_podcast_extraction(raw)
    assert len(result.entities) == 1
    entity = result.entities[0]
    assert entity.entity_type == "farm"
    assert entity.canonical_id is None


# ---------------------------------------------------------------------------
# canonical_id sanitiser
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw",
    [
        None,
        "Unknown",
        "unknown",
        "N/A",
        "none",
        "",
        "   ",
        "---------- [CO | cauca, CO]",
        "-----",
    ],
)
def test_canonical_id_junk_becomes_none(raw):
    assert normalize_canonical_id(raw) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Finca Nacimiento", "Finca Nacimiento"),
        ("  Kenya  ", "Kenya"),
        ("Finca X.", "Finca X"),
        ("- Los Pirineos -", "Los Pirineos"),
        ("Wet Hulled", "Wet Hulled"),
        ("Finca D'Angelo", "Finca D'Angelo"),
    ],
)
def test_canonical_id_real_values_preserved(raw, expected):
    assert normalize_canonical_id(raw) == expected


def test_canonical_id_is_sanitised_on_model_field():
    entity = PodcastEntity(
        entity_type="farm",
        raw_name="Finca",
        canonical_id="---------- [CO | cauca, CO]",
    )
    assert entity.canonical_id is None

    entity = PodcastEntity(entity_type="farm", raw_name="Finca", canonical_id="Unknown")
    assert entity.canonical_id is None

    entity = PodcastEntity(entity_type="farm", raw_name="Finca", canonical_id="Finca Nacimiento")
    assert entity.canonical_id == "Finca Nacimiento"
