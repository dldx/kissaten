"""API-level tests for read-time tasting-note canonicalisation.

A bean carrying the raw note ``Raisins`` must aggregate under the canonical
``Raisin`` at query time, without rewriting ``coffee_beans.tasting_notes``.
"""

import pytest

from kissaten.api.db import conn

_ROASTER = "Canonicalization Test Roaster"
_SLUGS = ("zz-tasting-note-canonical-1", "zz-tasting-note-canonical-2")
_CATEGORY_ROWS = [
    ("Raisin", "Fruity", "Dried Fruit", "Raisin", 0.95),
    ("Raisins", "Fruity", "Dried Fruit", "Raisin", 0.95),
]


@pytest.mark.asyncio
async def test_tasting_note_canonicalization_end_to_end(client):
    next_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM coffee_beans").fetchone()[0]
    bean_ids = [next_id, next_id + 1]

    try:
        conn.executemany(
            """
            INSERT INTO coffee_beans
                (id, name, roaster, url, is_single_origin, is_tasting_kit,
                 requires_review, in_stock, tasting_notes, scraped_at,
                 clean_url_slug)
            VALUES (?, ?, ?, ?, true, false, false, true, ?, current_timestamp, ?)
            """,
            [
                (
                    bean_ids[0],
                    "Canonical Raisin One",
                    _ROASTER,
                    "https://example.test/raisin-1",
                    ["Raisin"],
                    _SLUGS[0],
                ),
                (
                    bean_ids[1],
                    "Canonical Raisins Two",
                    _ROASTER,
                    "https://example.test/raisins-2",
                    ["Raisins"],
                    _SLUGS[1],
                ),
            ],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO tasting_notes_categories VALUES (?, ?, ?, ?, ?)",
            _CATEGORY_ROWS,
        )
        conn.commit()

        # Scope the (cached) aggregation endpoint to our unique roaster so the
        # response cannot collide with another test's cached key.
        response = client.get("/v1/tasting-note-categories", params={"roaster": _ROASTER})
        assert response.status_code == 200, response.text

        categories = response.json()["data"]["categories"]
        entries = [entry for rows in categories.values() for entry in rows]
        raisin_entries = [entry for entry in entries if entry["tertiary_category"] == "Raisin"]

        # The aliased "Raisins" category row is dropped, so only the canonical
        # "Raisin" note remains — no duplicate chip.
        assert len(raisin_entries) == 1
        raisin = raisin_entries[0]
        assert raisin["primary_category"] == "Fruity"
        assert raisin["secondary_category"] == "Dried Fruit"
        assert raisin["tasting_notes"] == ["Raisin"]
        assert raisin["bean_count"] == 2
        assert raisin["tasting_notes_with_counts"] == [{"note": "Raisin", "bean_count": 2}]
        assert all(note["note"] != "Raisins" for note in raisin["tasting_notes_with_counts"])

        # An aliased input resolves to the canonical row and counts every variant.
        details = client.get("/v1/tasting-notes/Raisins/details")
        assert details.status_code == 200, details.text
        payload = details.json()["data"]
        assert payload["tasting_note"] == "Raisin"
        assert payload["beans_using_note"] == 2
    finally:
        conn.execute("DELETE FROM coffee_beans WHERE id IN (?, ?)", bean_ids)
        conn.execute(
            "DELETE FROM tasting_notes_categories WHERE tasting_note IN (?, ?)",
            ["Raisin", "Raisins"],
        )
        conn.commit()
