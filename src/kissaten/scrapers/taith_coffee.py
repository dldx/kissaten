"""Scraper for Taith Coffee.

Taith Coffee is a specialty coffee roaster based in Lewes, UK.
Website: https://taithcoffee.com
"""

import csv
import json
import logging
import re
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from ..ai import CoffeeDataExtractor
from ..ai.jev.common import strip_accents
from ..schemas import CoffeeBean
from .base import BaseScraper
from .registry import register_scraper

logger = logging.getLogger(__name__)

_DATABASE_DIR = Path(__file__).parent.parent / "database"
_COUNTRY_CODES_PATH = _DATABASE_DIR / "countrycodes.csv"
_VARIETAL_MAPPINGS_PATH = _DATABASE_DIR / "varietal_mappings.json"

# Process families for the name-consistency guard. Two process strings
# contradict each other only when each names a family and the families are
# disjoint, so "Anaerobic Natural" vs "Natural" is consistent while "Honey"
# vs "Natural" is not.
_PROCESS_FAMILIES = ("natural", "washed", "honey", "anaerobic", "decaf", "lactic", "carbonic")

# Descriptors that appear in the varietal mapping but name no actual varietal;
# matching one in a bean name would flag ordinary product names ("Blend",
# "Organic", "Peaberry") without any real varietal contradiction.
_GENERIC_VARIETAL_TERMS = frozenset(
    {"blend", "mixed", "unknown", "varies", "various", "organic", "peaberry", "hybrid", "hybird", "ea decaf"}
)


def _normalize_match_text(value: str | None) -> str:
    """Lowercase, accent-strip and space-normalize text for word matching."""
    if not value:
        return ""
    normalized = strip_accents(str(value).strip().lower())
    return re.sub(r"[^a-z0-9]+", " ", normalized).strip()


def _compact_match_text(value: str | None) -> str:
    """Lowercase, accent-strip and strip all separators for containment tests."""
    return re.sub(r"[^a-z0-9]+", "", _normalize_match_text(value))


def _contains_term(haystack: str, term: str) -> bool:
    """Word-boundary containment on already-normalized lowercase text."""
    if not haystack or not term:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", haystack) is not None


def _iter_matched_phrases(text: str, lookup: dict, max_words: int) -> Iterator[str]:
    """Yield every phrase of ``text`` present in ``lookup`` (word-boundary safe).

    ``text`` must already be normalized to single-space-separated lowercase
    words. The mapping is the pre-normalized phrase -> value lookup; walking
    the name's word n-grams upper-bounded by ``max_words`` is far cheaper than
    scanning every phrase with a regex (the varietal mapping alone holds ~1.9k
    phrases, which overflows Python's compiled-pattern cache).
    """
    words = text.split()
    for start in range(len(words)):
        for size in range(min(max_words, len(words) - start), 0, -1):
            phrase = " ".join(words[start : start + size])
            if phrase in lookup:
                yield phrase


def _process_families_in(value: str | None) -> frozenset[str]:
    """Process families named by a name/process string (e.g. "Honey Waterfall" -> {"honey"})."""
    text = _normalize_match_text(value)
    if not text:
        return frozenset()
    return frozenset(family for family in _PROCESS_FAMILIES if _contains_term(text, family))


@lru_cache(maxsize=1)
def _load_country_codes() -> tuple[dict[str, str], dict[str, str]]:
    """Load the bundled country codes once per process.

    Returns ``(name_to_code, any_to_code)``: the first maps accent/case
    normalized country *names* to alpha-2 codes (used to scan bean names); the
    second additionally accepts alpha-2/alpha-3 codes, so an extracted country
    of "ET" or "ETH" resolves to "ET". Both are empty when the CSV is missing,
    in which case the guard degrades to its process/variety checks.
    """
    name_to_code: dict[str, str] = {}
    any_to_code: dict[str, str] = {}
    try:
        with open(_COUNTRY_CODES_PATH, encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                code = (row.get("alpha-2") or "").strip().upper()
                if not code:
                    continue
                name = _normalize_match_text(row.get("name"))
                if name:
                    name_to_code.setdefault(name, code)
                    any_to_code[name] = code
                for column in ("alpha-2", "alpha-3"):
                    key = _normalize_match_text(row.get(column))
                    if key:
                        any_to_code.setdefault(key, code)
    except FileNotFoundError:
        logger.warning(f"Country codes CSV not found at {_COUNTRY_CODES_PATH}")
    return name_to_code, any_to_code


@lru_cache(maxsize=1)
def _country_name_index() -> tuple[dict[str, str], int]:
    """Country-name lookup for the name scan, with its longest phrase length."""
    name_to_code, _ = _load_country_codes()
    max_words = max((name.count(" ") + 1 for name in name_to_code), default=1)
    return name_to_code, max_words


@lru_cache(maxsize=1)
def _load_varietal_synonym_groups() -> dict[str, frozenset[str]]:
    """Map each normalized varietal term to its mapping row's synonym set.

    The name scan looks for any term (``original_name`` or a canonical name)
    as a word in the bean name. Once a term matches, the extracted variety is
    consistent only if one of the row's terms appears in it; grouping a row's
    terms together treats spelling variants like "Geisha" and "Gesha" as the
    same varietal. Country names are dropped because the country check owns
    them (otherwise "Kenya AA" with variety "SL28" would be flagged).
    """
    name_to_code, _ = _load_country_codes()
    groups: dict[str, frozenset[str]] = {}
    try:
        with open(_VARIETAL_MAPPINGS_PATH, encoding="utf-8") as f:
            rows = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        logger.warning(f"Varietal mappings not found or unreadable at {_VARIETAL_MAPPINGS_PATH}")
        return groups

    for row in rows:
        if not isinstance(row, dict):
            continue
        terms: set[str] = set()
        for value in (row.get("original_name"), *(row.get("canonical_names") or [])):
            normalized = _normalize_match_text(value)
            if len(normalized) < 4:
                continue
            if normalized in name_to_code or normalized in _GENERIC_VARIETAL_TERMS:
                continue
            terms.add(normalized)
        for term in terms:
            groups[term] = frozenset(groups.get(term, frozenset()) | terms)
    return groups


@lru_cache(maxsize=1)
def _varietal_term_index() -> tuple[dict[str, frozenset[str]], int]:
    """Varietal synonym lookup for the name scan, with its longest phrase length."""
    groups = _load_varietal_synonym_groups()
    max_words = max((term.count(" ") + 1 for term in groups), default=1)
    return groups, max_words


def _bean_name_contradicts_details(bean) -> bool:
    """Whether the extracted name contradicts the first origin's details.

    Deterministic backstop for pages whose SEO ``<title>``/og:title is
    stale: the extractor is told to take ``name`` from the visible product
    heading, but when the name (however it was sourced) names a country,
    process family or varietal that disagrees with the extracted origin,
    the bean must be triaged instead of trusted. Conservative by design:
    missing/None/empty facts return False, so a partial extraction is never
    hidden by this rule alone.

    Args:
        bean: Extracted CoffeeBean to inspect

    Returns:
        True when the name contradicts the first origin's details
    """
    name = _normalize_match_text(getattr(bean, "name", None))
    if not name:
        return False
    origins = getattr(bean, "origins", None) or []
    if not origins:
        return False
    first = origins[0]

    # Country: only comparable for single-origin coffees, where the one
    # country can be checked against the name. The name may name several
    # countries; it contradicts only when none of them is the extracted
    # origin, so "South Sudan" is not contradicted by its "Sudan" word.
    is_single_origin = bool(getattr(bean, "is_single_origin", True)) or len(origins) == 1
    if is_single_origin:
        _, any_to_code = _load_country_codes()
        origin_code = any_to_code.get(_normalize_match_text(getattr(first, "country", None)))
        if origin_code:
            country_index, country_max_words = _country_name_index()
            mentioned_codes = {
                country_index[phrase] for phrase in _iter_matched_phrases(name, country_index, country_max_words)
            }
            if mentioned_codes and origin_code not in mentioned_codes:
                return True

    # Process: family words contradict only when disjoint, so an
    # "Anaerobic Natural" process does not contradict a "Natural" name,
    # while "Honey" vs "Natural" does.
    name_families = _process_families_in(name)
    process_families = _process_families_in(getattr(first, "process", None))
    if name_families and process_families and name_families.isdisjoint(process_families):
        return True

    # Varietal: only meaningful when the extractor recovered a variety.
    # A matched name term is consistent when any term of its mapping row
    # appears in the variety (treating "Geisha"/"Gesha" as one varietal).
    variety = _compact_match_text(getattr(first, "variety", None))
    if variety:
        varietal_index, varietal_max_words = _varietal_term_index()
        for phrase in _iter_matched_phrases(name, varietal_index, varietal_max_words):
            compact_synonyms = {_compact_match_text(synonym) for synonym in varietal_index[phrase]}
            if not any(synonym and synonym in variety for synonym in compact_synonyms):
                return True
    return False


@register_scraper(
    name="taith-coffee",
    display_name="Taith Coffee",
    roaster_name="Taith Coffee",
    website="https://taithcoffee.com",
    description="Specialty coffee roaster from Lewes, UK",
    requires_api_key=True,
    currency="GBP",
    country="United Kingdom",
    status="available",
)
class TaithCoffeeScraper(BaseScraper):
    """Scraper for Taith Coffee with AI-powered extraction."""

    def __init__(self, api_key: str | None = None):
        """Initialize Taith Coffee scraper.

        Args:
            api_key: Google API key for Gemini. If None, will try environment variable.
        """
        super().__init__(
            roaster_name="Taith Coffee",
            base_url="https://taithcoffee.com",
            rate_limit_delay=1.0,
            max_retries=3,
            timeout=30.0,
        )

        # Initialize AI extractor
        self.ai_extractor = CoffeeDataExtractor(api_key=api_key)

    def _apply_product_flags(self, bean, url: str, is_new: bool = True) -> None:
        """Review-flag beans whose name contradicts their extracted details.

        The base implementation overwrites ``requires_review`` for new
        products, so Taith's deterministic name/detail contradiction check
        runs after it and OR-s its verdict into the flag. Only new products
        are checked, matching the base rule that stock-update diffs never
        re-hide approved products.
        """
        super()._apply_product_flags(bean, url, is_new)
        if is_new and _bean_name_contradicts_details(bean):
            bean.requires_review = True

    async def get_store_urls(self) -> list[str]:
        """Get store URLs to scrape.

        Returns:
            List containing the coffee collection URL
        """
        return ["https://taithcoffee.com/shop/coffee"]

    async def _scrape_new_products(self, product_urls: list[str]) -> list[CoffeeBean]:
        """Scrape new products using full AI extraction.

        Args:
            product_urls: List of URLs for new products

        Returns:
            List of newly scraped CoffeeBean objects
        """
        if not product_urls:
            return []

        async def get_new_product_urls(store_url: str) -> list[str]:
            return product_urls

        if self.ai_extractor:
            return await self.scrape_with_ai_extraction(
                extract_product_urls_function=get_new_product_urls,
                ai_extractor=self.ai_extractor,
                use_playwright=False,
            )
        logger.warning("AI extractor not available - traditional scraping not implemented for atmans Coffee")
        return []


    async def _extract_product_urls_from_store(self, store_url: str) -> list[str]:
        """Extract product URLs from store page.

        Args:
            store_url: URL of the store page

        Returns:
            List of product URLs
        """
        soup = await self.fetch_page(store_url)
        if not soup:
            return []

        # Custom selectors for Taith Coffee's Squarespace structure
        custom_selectors = [
            'a[href*="/shop/p/"]',  # Direct product links
            ".product-link",  # Generic product links
            ".product-item a",  # Product item links
        ]

        # Use the base class method for extracting product URLs
        return self.extract_product_urls_from_soup(
            soup,
            url_path_patterns=["/shop/p/"],
            selectors=custom_selectors,
        )
