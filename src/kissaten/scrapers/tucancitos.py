"""Tucancitos & Cafeteros scraper implementation with Shopify JSON extraction.

Tucancitos & Cafeteros (tucancitos.cz) is a Czech specialty-coffee brand
roasting beans from their own plantations in Panama and Colombia.

Store notes (verified 2026-12):
- Shopify Markets localized storefront. The English feed lives at
  ``/en-cz/products.json`` and the Czech feed at ``/products.json``; both
  report the identical CZK prices, so the localized EN feed is used (English
  titles/descriptions save AI translation work) with the currency pinned to
  CZK.
- ``/en-cz/collections/coffee`` renders the 12 coffee products in HTML, but
  its ``products.json`` endpoint returns an empty list (a Shopify Markets
  quirk), so we scrape the all-products feed instead and filter non-coffee
  by Shopify ``product_type``: every merch/equipment item ("Plush toucan",
  Hario drippers, AeroPress filters, ...) is typed ``Supplements`` while
  every coffee has an empty ``product_type``.
- Canonical product URLs are the localized ``/en-cz/products/<handle>`` form,
  which is exactly what the base class builds from the products.json base —
  no URL normalization needed.
- Each product page carries a static spec table (``div.mx-coffee-info``)
  with variety / origin / region / altitude / farm / harvest year /
  processing / brewing methods / cupping score / roast level / body /
  acidity — fields the products.json ``body_html`` does not structure. So we
  scrape product pages and prune the soup to that table (plus the injected
  Shopify JSON context) to keep AI token usage low.
"""

import logging

from bs4 import BeautifulSoup

from .registry import register_scraper
from .shopify_base import ShopifyJsonScraper

logger = logging.getLogger(__name__)


@register_scraper(
    name="tucancitos",
    display_name="Tucancitos & Cafeteros",
    roaster_name="Tucancitos & Cafeteros",
    website="https://www.tucancitos.cz",
    description="Czech specialty coffee roaster growing and roasting coffee from their own "
    "plantations in Panama and Colombia",
    requires_api_key=True,
    currency="CZK",
    country="Czechia",
    status="available",
)
class TucancitosScraper(ShopifyJsonScraper):
    """Scraper for Tucancitos & Cafeteros (tucancitos.cz) using Shopify products.json."""

    def __init__(self, api_key: str | None = None):
        """Initialize Tucancitos & Cafeteros scraper.

        Args:
            api_key: Google API key for Gemini. If None, will try environment variable.
        """
        super().__init__(
            roaster_name="Tucancitos & Cafeteros",
            base_url="https://www.tucancitos.cz",
            products_json_urls=["https://www.tucancitos.cz/en-cz/products.json"],
            scrape_product_pages=True,
            cache_product_pages=False,
            rate_limit_delay=2.0,
            max_retries=3,
            timeout=30.0,
            use_optimized_mode=False,
        )

        # Both the Czech and the localized EN feed report CZK prices (verified
        # via og:price:currency on product pages), so pin the store currency to
        # prevent any Shopify Markets geolocation from overriding it.
        self.store_currency = "CZK"
        self._currency_detected = True

        # Belt-and-braces slug excludes on top of the product_type filter.
        self.exclude_slugs = [
            "subscription",
            "gift-card",
            "gift",
            "wholesale",
        ]

        if api_key:
            from ..ai import CoffeeDataExtractor

            self.ai_extractor = CoffeeDataExtractor(api_key=api_key)

    async def _extract_product_urls_from_store(self, store_url: str) -> list[str]:
        """Extract product URLs, keeping only coffee beans.

        The site's curated ``/en-cz/collections/coffee`` collection returns an
        empty ``products.json`` (Shopify Markets quirk), so we scrape the
        all-products feed and filter explicitly on Shopify ``product_type``:
        the store types every merch/equipment item ("Plush toucan", Hario
        drippers, AeroPress filters, ...) as ``Supplements`` while coffee
        beans have an empty ``product_type``.
        """
        products = await self._fetch_all_shopify_products(store_url)
        found_urls = []

        for product in products:
            handle = product.get("handle")
            if not handle:
                continue

            # Skip merch/equipment — the store classes them as "Supplements".
            if product.get("product_type") == "Supplements":
                logger.debug(f"Skipping non-coffee product type: {handle} ({product.get('product_type')})")
                continue

            # Skip explicitly excluded product slugs (matches if slug is a substring of handle).
            if any(slug in handle for slug in self.exclude_slugs):
                logger.debug(f"Skipping excluded product slug: {handle}")
                continue

            # Build product URL using the base of the products.json URL.
            # The site's canonical product URLs already use the localized
            # /en-cz/products/<handle> form, so no further normalization.
            base_path = store_url.replace("/products.json", "")
            url = f"{base_path}/products/{handle}"

            # Preprocess the URL (e.g. to remove collection segments).
            url = self.preprocess_product_url(url)

            # Store metadata for later enrichment and stock status.
            self._shopify_product_data[url] = product

            # A product is in stock if any of its variants are available.
            is_available = any(v.get("available", False) for v in product.get("variants", []))
            self._shopify_stock_status[url] = is_available

            # Filter out non-coffee products using base class logic.
            if self.is_coffee_product_url(url) and self.is_coffee_product_name(product.get("title", "")):
                found_urls.append(url)

        # A product appearing multiple times (overlapping feeds) must be counted once.
        return self.deduplicate_urls(found_urls)

    def preprocess_product_soup(self, soup: BeautifulSoup) -> BeautifulSoup:
        """Filter the product page HTML down to the static bean spec table.

        Tucancitos product pages carry a static spec table
        (``div.mx-coffee-info``) with variety, origin, region, altitude,
        farm, harvest year, processing, brewing methods, cupping score,
        roast level, body intensity and acidity — structured fields the
        products.json ``body_html`` only mentions in prose. Everything else
        on the page (tabs, brew recipes, recommendations, Instagram) is
        noise, so we keep only the spec table. The product name, price,
        variants and description are preserved via the Shopify JSON context
        injected AFTER this hook returns.
        """
        spec_table = soup.select_one("div.mx-coffee-info")
        if not spec_table:
            return soup

        logger.debug("Limiting extraction to div.mx-coffee-info spec table")
        minimal = BeautifulSoup("<html><head></head><body></body></html>", "html.parser")
        minimal.body.append(spec_table)
        return minimal
