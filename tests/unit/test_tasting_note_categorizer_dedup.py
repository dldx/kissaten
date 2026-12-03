"""Regression guard: known spelling/plural variants must not regrow the CSV.

``TastingNoteCategorizer.get_notes_to_process`` used to subtract raw strings, so
``Raisins`` looked like a brand-new note whenever ``Raisin`` was already curated.
These tests stub the DB/CSV accessors so the categoriser runs without DuckDB or
any network/LLM dependency.
"""

from unittest.mock import patch

from kissaten.ai.tasting_note_categorizer import TastingNoteCategorizer, TastingNoteCategory


def _categorizer() -> TastingNoteCategorizer:
    """Build an uninitialised categoriser (skips lexicon + PydanticAI agents)."""
    return TastingNoteCategorizer.__new__(TastingNoteCategorizer)


def _existing(note: str) -> TastingNoteCategory:
    return TastingNoteCategory(
        tasting_note=note,
        primary_category="Fruity",
        secondary_category="Dried Fruit",
        tertiary_category=note,
        confidence=1.0,
    )


def _notes_to_process(db_notes: list[str], existing_notes: list[str], *, update_tertiary: bool = False) -> list[str]:
    categorizer = _categorizer()
    existing = {note: _existing(note) for note in existing_notes}
    with (
        patch.object(categorizer, "get_unique_tasting_notes_from_db", return_value=db_notes),
        patch.object(categorizer, "get_existing_categorizations", return_value=existing),
    ):
        return categorizer.get_notes_to_process(update_tertiary=update_tertiary)


def test_plural_variant_of_existing_note_is_not_new():
    result = _notes_to_process(["Raisin", "Raisins"], ["Raisin"])
    assert "Raisins" not in result
    assert result == []


def test_genuinely_new_note_is_returned():
    result = _notes_to_process(["Raisin", "Bergamot", "Zzzz"], ["Raisin"])
    assert "Bergamot" in result
    assert "Zzzz" in result
    assert "Raisin" not in result


def test_spacing_variant_of_existing_note_is_not_new():
    result = _notes_to_process(["Blackcurrant", "Black Currants"], ["Blackcurrant"])
    assert "Black Currants" not in result
    assert result == []


def test_update_tertiary_still_includes_existing_note_needing_tertiary():
    categorizer = _categorizer()
    existing = {
        "Raisin": TastingNoteCategory(
            tasting_note="Raisin",
            primary_category="Fruity",
            secondary_category="Dried Fruit",
            tertiary_category=None,
            confidence=1.0,
        )
    }
    with (
        patch.object(
            categorizer,
            "get_unique_tasting_notes_from_db",
            return_value=["Raisin", "Raisins"],
        ),
        patch.object(categorizer, "get_existing_categorizations", return_value=existing),
    ):
        result = categorizer.get_notes_to_process(update_tertiary=True)

    # Raisins is a known variant (not new), but the existing Raisin row is still
    # picked up because it lacks a tertiary category.
    assert "Raisins" not in result
    assert "Raisin" in result
