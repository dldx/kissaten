"""Tests for tasting-note plural/spelling canonicalisation.

Covers the token/key helpers, alias-map construction on a synthetic CSV (including
a same-word pair whose categories conflict, resolved via an override), and the
lookup against the generated asset checked into ``src/kissaten/database``.
"""

import csv
import json
from pathlib import Path

from kissaten.ai.tasting_note_normalization import (
    build_tasting_note_aliases,
    load_tasting_note_aliases,
    normalize_tasting_note,
    singularize_token,
    tasting_note_key,
)
from kissaten.api.db import build_tasting_note_rows

CSV_HEADER = ["tasting_note", "primary_category", "secondary_category", "tertiary_category", "confidence"]

_SHIPPED_CSV = Path(__file__).resolve().parents[2] / "src" / "kissaten" / "database" / "tasting_notes_categorized.csv"


def test_singularize_token():
    assert singularize_token("berries") == "berry"
    assert singularize_token("dates") == "date"
    assert singularize_token("boxes") == "box"
    assert singularize_token("dresses") == "dress"
    assert singularize_token("glass") == "glass"
    assert singularize_token("figs") == "fig"
    assert singularize_token("s") == "s"


def test_singularize_token_preserves_case():
    assert singularize_token("Berries") == "Berry"
    assert singularize_token("DATES") == "DATE"
    assert singularize_token("Boxes") == "Box"


def test_tasting_note_key_collapses_spelling_variants():
    assert tasting_note_key("Black-Raspberry") == tasting_note_key("Black Raspberry")
    assert tasting_note_key("Grape Fruit") == tasting_note_key("Grapefruit")
    assert tasting_note_key("Baker's Chocolate") == tasting_note_key("Bakers Chocolate")
    assert tasting_note_key("Baker\u2019s Chocolate") == tasting_note_key("Bakers Chocolate")
    assert tasting_note_key("") == ""


def test_tasting_note_key_singularizes_plurals():
    assert tasting_note_key("Raisins") == tasting_note_key("Raisin")
    assert tasting_note_key("Dates") == tasting_note_key("Date")
    assert tasting_note_key("Wine Gums") == tasting_note_key("Wine Gum")


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADER)
        writer.writerows(rows)


def _temp_csv(tmp_path: Path) -> Path:
    path = tmp_path / "tasting_notes.csv"
    _write_csv(
        path,
        [
            # Identical categories: alias, no override.
            ["Raisin", "Fruity", "Dried Fruit", "Raisin", "0.95"],
            ["Raisins", "Fruity", "Dried Fruit", "Raisin", "0.95"],
            ["Date", "Fruity", "Dried Fruit", "Date", "0.95"],
            ["Dates", "Fruity", "Dried Fruit", "Date", "0.95"],
            # Conflicting categories: the tertiary-bearing, higher-confidence row
            # wins and PREFERRED_CANONICAL renames it to "Wine Gum" -> override.
            ["Wine Gum", "Fruity", "", "", "0.6"],
            ["Wine Gums", "Fruity", "", "", "0.6"],
            ["Winegums", "Fruity", "", "", "0.6"],
            ["Winegum", "Alcohol/Fermented", "Alcohol/Fermented", "Winey", "0.9"],
            # Display-name scoring: spaced words beat closed compounds even when
            # the closed form has a slightly higher confidence (so it backs the
            # categories).
            ["Black Tea", "Floral", "", "", "0.9"],
            ["Blacktea", "Floral", "", "", "0.95"],
            ["Baking Spice", "Spices", "", "", "0.85"],
            ["Baking Spices", "Spices", "", "", "0.9"],
            # An exact tertiary match pins the canonical spelling.
            ["Black Berry", "Fruity", "Berry", "Blackberry", "0.9"],
            ["Black Berries", "Fruity", "Berry", "Blackberry", "0.9"],
            ["Blackberries", "Fruity", "Berry", "Blackberry", "0.95"],
            ["Blackberry", "Fruity", "Berry", "Blackberry", "0.95"],
            # Same-word surface variants always merge; the category
            # disagreement is resolved by choosing the tertiary-bearing row's
            # categories and recording them in an override.
            ["Jaffa Cake", "Cocoa", "", "", "0.8"],
            ["Jaffa Cakes", "Fruity", "Citrus Fruit", "Orange", "0.8"],
        ],
    )
    return path


def test_build_tasting_note_aliases(tmp_path):
    data = build_tasting_note_aliases(_temp_csv(tmp_path))

    assert data["version"] == 1
    assert set(data) == {"version", "aliases", "category_overrides"}

    # Identical-category plural groups become aliases with no overrides.
    assert data["aliases"]["Raisins"] == "Raisin"
    assert "Raisin" not in data["aliases"]
    assert data["aliases"]["Dates"] == "Date"
    assert "Raisin" not in data["category_overrides"]
    assert "Date" not in data["category_overrides"]

    # Conflicting group: canonical is the preferred spelling, backed by Winegum.
    assert data["aliases"]["Winegum"] == "Wine Gum"
    assert data["aliases"]["Wine Gums"] == "Wine Gum"
    assert data["aliases"]["Winegums"] == "Wine Gum"
    assert "Wine Gum" not in data["aliases"]
    assert data["category_overrides"]["Wine Gum"] == {
        "primary_category": "Alcohol/Fermented",
        "secondary_category": "Alcohol/Fermented",
        "tertiary_category": "Winey",
        "confidence": 0.9,
    }

    # Display-name scoring: spaced/singular forms win over closed compounds and
    # exact tertiary matches win outright.
    assert data["aliases"]["Blacktea"] == "Black Tea"
    assert "Black Tea" not in data["aliases"]
    assert data["aliases"]["Baking Spices"] == "Baking Spice"
    assert "Baking Spice" not in data["aliases"]
    assert data["aliases"]["Black Berry"] == "Blackberry"
    assert data["aliases"]["Black Berries"] == "Blackberry"
    assert data["aliases"]["Blackberries"] == "Blackberry"
    assert "Blackberry" not in data["aliases"]

    # Same-word variants merge even when the CSV rows disagree on category: the
    # singular/display-winning spelling becomes canonical and the
    # tertiary-bearing row's categories are recorded as an override.
    assert data["aliases"]["Jaffa Cakes"] == "Jaffa Cake"
    assert "Jaffa Cake" not in data["aliases"]
    assert data["category_overrides"]["Jaffa Cake"] == {
        "primary_category": "Fruity",
        "secondary_category": "Citrus Fruit",
        "tertiary_category": "Orange",
        "confidence": 0.8,
    }


def test_build_tasting_note_aliases_is_deterministic(tmp_path):
    path = _temp_csv(tmp_path)
    first = build_tasting_note_aliases(path)
    second = build_tasting_note_aliases(path)
    assert first == second
    assert list(first["aliases"]) == sorted(first["aliases"])
    assert list(first["category_overrides"]) == sorted(first["category_overrides"])


def test_normalize_tasting_note_uses_generated_asset():
    assert normalize_tasting_note("Raisins") == "Raisin"
    assert normalize_tasting_note("Dates") == "Date"
    assert normalize_tasting_note("Winegums") == "Wine Gum"
    assert normalize_tasting_note("Zzzz") == "Zzzz"
    assert normalize_tasting_note(None) is None
    assert normalize_tasting_note("  Raisins  ") == "Raisin"


def test_load_missing_asset_returns_empty_structure(tmp_path):
    missing = tmp_path / "does_not_exist.json"
    data = load_tasting_note_aliases(missing, force_reload=True)
    assert data == {"version": 1, "aliases": {}, "category_overrides": {}}


def test_load_malformed_asset_returns_empty_structure(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"aliases": []}), encoding="utf-8")
    data = load_tasting_note_aliases(bad, force_reload=True)
    assert data == {"version": 1, "aliases": {}, "category_overrides": {}}


def test_build_tasting_note_rows_applies_overrides_and_cleans_nulls():
    rows = build_tasting_note_rows(_SHIPPED_CSV)

    # One tuple per CSV row, raw rows preserved. Derive the expected count from
    # the CSV itself so a legitimate categorisation run does not break the test.
    with open(_SHIPPED_CSV, encoding="utf-8", newline="") as f:
        expected = sum(1 for _ in csv.DictReader(f))
    assert len(rows) == expected

    by_note = {row[0]: row for row in rows}

    # Canonical override wins over the raw CSV row (Bruised Plum's own row is
    # Other/blank/blank; the override takes Bruised Plums' Fruity categorisation).
    assert by_note["Bruised Plum"][1:4] == ("Fruity", "Other Fruit", "Plum")

    # Literal "null" category cells become Python None.
    assert by_note["Boquete Rojo"][1:4] == (None, None, None)

    # Both raw spellings stay as rows; canonicalisation happens at query time.
    assert "Raisin" in by_note
    assert "Raisins" in by_note
