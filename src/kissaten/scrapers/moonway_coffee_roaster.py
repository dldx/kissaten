"""Moonway Coffee Roaster scraper implementation with Shopify JSON extraction."""

import logging

from .registry import register_scraper
from .shopify_base import ShopifyJsonScraper

logger = logging.getLogger(__name__)

# curl_cffi requests from a datacenter IP can be geo/market-detected by
# Shopify Markets and served converted prices. Passing country=HK pins
# Moonway's home market so products.json always reports HKD prices.
# (Verified: country=US and country=HK currently return identical HKD
# prices, but the pin keeps that true if Markets is enabled later.)
_MARKET_PARAM = "country=HK"


@register_scraper(
    name="moonway-coffee-roaster",
    display_name="Moonway Coffee Roaster",
    roaster_name="Moonway Coffee Roaster",
    website="https://moonwayroaster.coffee",
    description="Specialty coffee roaster in Hong Kong focused on competition-level "
    "(Cup of Excellence / auction) single origins and rare varieties such as geisha "
    "and sudan rume, with a bilingual EN/zh storefront.",
    requires_api_key=True,
    currency="HKD",
    country="Hong Kong",
    status="available",
)
class MoonwayCoffeeRoasterScraper(ShopifyJsonScraper):
    """Scraper for Moonway Coffee Roaster (moonwayroaster.coffee)."""

    def __init__(self, api_key: str | None = None):
        """Initialize the Moonway Coffee Roaster scraper.

        Args:
            api_key: Google API key for Gemini. If None, will try environment variable.
        """
        super().__init__(
            roaster_name="Moonway Coffee Roaster",
            base_url="https://moonwayroaster.coffee",
            # There is no dedicated coffee-only collection ("frontpage" is
            # titled "Filter coffee" but omits 7 real bean products that only
            # appear in the all-products feed), so the full catalogue is
            # scraped and non-coffee items are filtered out via exclude_slugs
            # and is_coffee_product_name.
            products_json_urls=["https://moonwayroaster.coffee/products.json"],
            # Bean details (variety, altitude, process, tasting notes) exist
            # only inside label *images* on the product pages; body_html is
            # empty and there are no accordions or hidden panels. Page HTML
            # adds nothing the products.json payload (title/tags/variants)
            # doesn't already carry, so skip product pages entirely.
            scrape_product_pages=False,
            cache_product_pages=False,
            rate_limit_delay=1.0,
            max_retries=3,
            timeout=30.0,
            use_optimized_mode=True,
        )

        # Home market is pinned via country=HK (see _fetch_all_shopify_products).
        # Force the currency to HKD and mark it as detected so the
        # collection-page detection path in _scrape_new_products (which could
        # see a geo-converted currency) is skipped.
        self.store_currency = "HKD"
        self._currency_detected = True

        # Exclude non-coffee products: branded merchandise (cup, tote-style
        # bag), the paid brewing/cupping session, and the coffee-liqueur
        # collaboration ("Moonlight Orchard" is a cachaça coffee-liqueur
        # product, not roasted beans).
        self.exclude_slugs = [
            "moon-way-cup",
            "2-tone-bag",
            "1-on-1",
            "moonlight-orchard",
        ]

        if api_key:
            from ..ai import CoffeeDataExtractor

            self.ai_extractor = CoffeeDataExtractor(api_key=api_key)

    async def _fetch_all_shopify_products(self, products_json_url: str) -> list[dict]:
        """Fetch all products from the products.json endpoint with the HK market pinned.

        Mirrors ``ShopifyJsonScraper._fetch_all_shopify_products`` but appends
        ``country=HK`` to each paginated request so Shopify Markets cannot
        geo-convert the prices away from Moonway's home HKD.
        """
        all_products = []
        page = 1
        limit = 250

        while True:
            url = f"{products_json_url}?{_MARKET_PARAM}&limit={limit}&page={page}"
            logger.info(f"Fetching Shopify products: {url}")

            data, use_playwright = await self._fetch_page_with_escalation(url)
            if data is None:
                if products_json_url not in self._failed_listing_urls:
                    self._failed_listing_urls.append(products_json_url)
                break

            products = data.get("products", [])
            if not products:
                break

            all_products.extend(products)
            logger.debug(f"Fetched {len(products)} products from page {page}")

            if len(products) < limit:
                break

            page += 1
            if use_playwright:
                logger.debug(f"Page {page - 1} escalated to Playwright; re-attempting httpx on page {page}.")

        return all_products

    def preprocess_product_url(self, url: str) -> str:
        """Strip the collection segment to match Moonway's canonical product URLs.

        ShopifyJsonScraper builds product URLs as
        ``<products.json base>/products/<handle>``, which yields a
        ``/collections/all/products/<handle>`` form. Moonway's canonical
        product pages are served at ``/products/<handle>``.
        """
        return url.replace("/collections/all/products/", "/products/")

    def is_coffee_product_name(self, name: str) -> bool:
        """Extend the base name filter with Moonway's non-bean product titles.

        The drip-bag customization service is published under a
        coffee-looking handle (``kenya-nyrie-gaikundo-...``) so it cannot be
        excluded by slug; its *title* is what identifies it. The brewing /
        cupping session service is caught here too as a belt-and-braces
        guard alongside the ``1-on-1`` slug exclusion.
        """
        if not super().is_coffee_product_name(name):
            return False

        name_lower = name.lower()
        non_bean_keywords = [
            "drip bag",
            "customization",
            "brewing/cupping",
            "dm for",
        ]
        return not any(keyword in name_lower for keyword in non_bean_keywords)
