"""Regression tests for the podcast entity-extractor output normalisation.

Gemini intermittently emits a bare (often markdown-fenced) JSON array instead of
the required ``{"entities": [...]}`` object. See the comment above
``normalise_podcast_extraction`` in ``src/kissaten/ai/podcast_tagger.py``.
"""

import json

import pytest

from kissaten.ai.podcast_tagger import normalise_podcast_extraction


def test_fenced_empty_array_becomes_empty_entities():
    result = normalise_podcast_extraction("```json\n[]\n```")
    assert result.entities == []


def test_fenced_populated_array_is_coerced_to_object():
    raw = '```json\n[{"entity_type":"farm","raw_name":"X","canonical_id":null}]\n```'
    result = normalise_podcast_extraction(raw)
    assert len(result.entities) == 1
    entity = result.entities[0]
    assert entity.entity_type == "farm"
    assert entity.raw_name == "X"
    assert entity.canonical_id is None


def test_plain_object_is_unchanged():
    raw = '{"entities": [{"entity_type": "origin", "raw_name": "Kenya", "canonical_id": null}]}'
    result = normalise_podcast_extraction(raw)
    assert len(result.entities) == 1
    assert result.entities[0].raw_name == "Kenya"


def test_object_missing_entities_key_becomes_empty_list():
    result = normalise_podcast_extraction('{"unexpected": "shape"}')
    assert result.entities == []


def test_genuinely_unparseable_input_raises():
    with pytest.raises(json.JSONDecodeError):
        normalise_podcast_extraction("not json at all")
