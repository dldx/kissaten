"""Unit tests for Taith Coffee's name-vs-details contradiction guard.

Squarespace product pages can serve a stale SEO ``<title>``/og:title that names
a different coffee than the visible product heading (e.g. Taith Coffee's
"Wilder Lazo • Natural • Geisha • Colombia" title over a "Finca Lerida • Honey
Waterfall • SL-34 • Panama" product). ``kissaten.scrapers.taith_coffee`` owns
the deterministic backstop (``_bean_name_contradicts_details``) that
review-flags such beans even when the extractor still takes ``name`` from the
stale title; ``TaithCoffeeScraper._apply_product_flags`` is the wiring that
OR-s the verdict into ``requires_review`` for new products.

The final class also covers the deterministic unescaping of literal
backslash-quoted strings the extraction model sometimes returns.

No network: beans are built in memory and passed straight to
``_apply_product_flags``, mirroring ``test_tasting_kit_flags.py``.
"""

import pytest

from kissaten.ai.extractor import _normalize_extracted_quotes
from kissaten.schemas import CoffeeBean
from kissaten.scrapers import taith_coffee
from kissaten.scrapers.taith_coffee import TaithCoffeeScraper, _bean_name_contradicts_details


def _make_bean(
    name: str,
    origins: list[dict] | None = None,
    *,
    is_single_origin: bool = True,
    requires_review: bool = False,
) -> CoffeeBean:
    return CoffeeBean(
        name=name,
        roaster="Taith Coffee",
        url="https://taithcoffee.com/shop/p/test-bean",
        origins=origins if origins is not None else [],
        price_options=[],
        is_single_origin=is_single_origin,
        requires_review=requires_review,
    )


@pytest.fixture
def scraper(monkeypatch):
    # Avoid constructing a real AI extractor (needs an API key + Agent),
    # mirroring the scraper fixtures in test_tasting_kit_flags.py.
    monkeypatch.setattr(taith_coffee, "CoffeeDataExtractor", lambda api_key=None: None)
    return TaithCoffeeScraper()


class TestCountryContradiction:
    """A country word in the name that differs from the extracted origin flags."""

    def test_stale_title_country_is_flagged(self, scraper):
        bean = _make_bean("Wilder Lazo Natural Geisha Colombia", origins=[{"country": "PE"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is True

    def test_real_taith_stale_title_case_is_flagged(self, scraper):
        # Actual page: the stale <title>/slug says "Wilder Lazo • Natural •
        # Geisha • Colombia" but the visible product is Finca Lerida Honey
        # Waterfall SL-34 Panama.
        bean = _make_bean(
            "Wilder Lazo • Natural • Geisha • Colombia",
            origins=[{"country": "PA", "process": "Honey Waterfall", "variety": "SL-34"}],
        )
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is True

    def test_matching_country_name_is_not_flagged(self, scraper):
        bean = _make_bean("Ethiopia Yirgacheffe", origins=[{"country": "Ethiopia"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False

    def test_matching_country_code_origin_is_not_flagged(self, scraper):
        bean = _make_bean("Kenya AA Washed", origins=[{"country": "KE", "process": "Washed"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False

    def test_alpha3_origin_code_resolves(self, scraper):
        bean = _make_bean("Kenya AA Washed", origins=[{"country": "KEN", "process": "Washed"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False

    def test_multi_origin_blend_not_flagged_by_country(self, scraper):
        bean = _make_bean(
            "Colombia Brazil Export Blend",
            origins=[{"country": "Colombia"}, {"country": "Brazil"}],
            is_single_origin=False,
        )
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False


class TestProcessFamilyContradiction:
    """Disjoint process families between name and extracted process flag."""

    def test_natural_name_vs_honey_process_is_flagged(self, scraper):
        bean = _make_bean("Wilder Lazo Natural Geisha", origins=[{"country": "PA", "process": "Honey Waterfall"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is True

    def test_honey_name_vs_honey_process_is_not_flagged(self, scraper):
        bean = _make_bean(
            "Finca Lerida • Honey Waterfall • SL-34 • Panama",
            origins=[{"country": "PA", "process": "Honey Waterfall", "variety": "SL-34"}],
        )
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False

    def test_washed_name_vs_washed_process_is_not_flagged(self, scraper):
        bean = _make_bean("Kenya AA Washed", origins=[{"country": "KE", "process": "Washed"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False

    def test_shared_family_word_among_several_is_not_flagged(self, scraper):
        # "Anaerobic Natural" process is consistent with a "Natural" name.
        bean = _make_bean("Natural Anaerobic Lot", origins=[{"country": "CO", "process": "Anaerobic Natural"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False


class TestVarietyContradiction:
    """A varietal named in the name but absent from the extracted variety flags."""

    def test_varietal_mismatch_is_flagged(self, scraper):
        bean = _make_bean("Wilder Lazo Natural Geisha", origins=[{"country": "PA", "variety": "Red Bourbon"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is True

    def test_matching_variety_is_not_flagged(self, scraper):
        bean = _make_bean("Wilder Lazo Natural Geisha", origins=[{"country": "PA", "variety": "Geisha"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False

    def test_canonical_spelling_matches_alias_in_name(self, scraper):
        # The mapping treats "Geisha" and "Gesha" as one varietal, so the
        # canonical spelling in the name matches the alias spelling in the
        # extracted variety (and vice versa).
        bean = _make_bean("Finca Gesha Lot 4", origins=[{"country": "PA", "variety": "Geisha"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False

    def test_hyphenated_varietal_matches_compact_variety(self, scraper):
        bean = _make_bean("SL-34 Washed Lot", origins=[{"country": "KE", "variety": "SL34", "process": "Washed"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False

    def test_unknown_name_varietal_does_not_flag(self, scraper):
        # The name names no varietal at all, so there is nothing to contradict.
        bean = _make_bean("Finca Lerida Washed", origins=[{"country": "PA", "variety": "Red Bourbon"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.requires_review is False


class TestTaithApplyProductFlagsOverride:
    """TaithCoffeeScraper._apply_product_flags OR-s the guard into the flag."""

    def test_contradiction_flagged_and_consistent_bean_left_alone(self, scraper):
        stale = _make_bean(
            "Wilder Lazo • Natural • Geisha • Colombia",
            origins=[{"country": "PA", "process": "Honey Waterfall", "variety": "SL-34"}],
        )
        scraper._apply_product_flags(stale, str(stale.url), is_new=True)
        assert stale.requires_review is True

        consistent = _make_bean(
            "Finca Lerida • Honey Waterfall • SL-34 • Panama",
            origins=[{"country": "PA", "process": "Honey Waterfall", "variety": "SL-34"}],
        )
        scraper._apply_product_flags(consistent, str(consistent.url), is_new=True)
        assert consistent.requires_review is False


class TestIsNewFalseBranch:
    """Stock-update diffs (is_new=False) never compute or clear the flag."""

    def test_is_new_false_preserves_existing_true(self, scraper):
        bean = _make_bean(
            "Wilder Lazo Natural Geisha Colombia",
            origins=[{"country": "PE"}],
            requires_review=True,
        )
        scraper._apply_product_flags(bean, str(bean.url), is_new=False)
        assert bean.requires_review is True

    def test_is_new_false_preserves_existing_false(self, scraper):
        bean = _make_bean("Wilder Lazo Natural Geisha Colombia", origins=[{"country": "PE"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=False)
        assert bean.requires_review is False


class TestGuardRobustness:
    """Missing/empty facts never raise and never flag on this rule alone."""

    def test_missing_name_returns_false(self, scraper):
        class BlankBean:
            name = None
            origins = [{"country": "PE"}]
            is_single_origin = True

        assert _bean_name_contradicts_details(BlankBean()) is False

    def test_missing_origins_returns_false(self, scraper):
        assert _bean_name_contradicts_details(_make_bean("Colombia", origins=[])) is False

    def test_blank_origin_bean_returns_false(self, scraper):
        assert _bean_name_contradicts_details(_make_bean("Colombia Export", origins=[{}])) is False

    def test_plain_bean_name_not_flagged(self, scraper):
        # Mirrors test_tasting_kit_flags.test_plain_bean_name_not_flagged.
        bean = _make_bean("Ethiopia Yirgacheffe", origins=[{"country": "Ethiopia"}])
        scraper._apply_product_flags(bean, str(bean.url), is_new=True)
        assert bean.is_tasting_kit is False
        assert bean.requires_review is False


class TestExtractedQuoteNormalization:
    """Literal backslash-escaped quotes from the model become real quotes."""

    def test_escaped_process_quotes_are_unescaped(self):
        # The double-encoding artifact seen on a Brandywine bean: the parsed
        # process holds the two-character sequence \" instead of a real quote.
        bean = _make_bean(
            "Coffee Sun - Fruit Punch",
            origins=[{"process": '\\"Advanced Washed\\" Thermal Shock'}],
        )

        normalized = _normalize_extracted_quotes(bean)

        assert normalized.origins[0].process == '"Advanced Washed" Thermal Shock'

    def test_clean_values_are_unchanged(self):
        bean = _make_bean(
            "Coffee Sun - Fruit Punch",
            origins=[{"process": "Washed", "variety": "Ombligon"}],
        )

        normalized = _normalize_extracted_quotes(bean)

        assert normalized.origins[0].process == "Washed"
        assert normalized.origins[0].variety == "Ombligon"
        assert normalized.name == "Coffee Sun - Fruit Punch"
