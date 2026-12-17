"""Quo Coffee scraper implementation with Shopify JSON extraction."""

import logging

from bs4 import BeautifulSoup

from .registry import register_scraper
from .shopify_base import ShopifyJsonScraper

logger = logging.getLogger(__name__)

# Pin the Swedish market on every products.json page fetch. Quo's Shopify
# backend (quocoffee.myshopify.com) serves geo/market-converted prices to
# datacenter IPs (SEK → EUR/USD observed), so each paginated request carries
# ``country=SE`` to force the home market and home currency (SEK).
_MARKET_PARAM = "country=SE"

# The public site (www.quocoffee.com) is a headless Framer storefront that
# links every product as ``/coffee/<shopify_product_id>`` — the Shopify
# ``/products/<handle>`` pages are not part of the public site at all.
_PUBLIC_SITE_BASE = "https://www.quocoffee.com"


@register_scraper(
    name="quo-coffee",
    display_name="Quo Coffee",
    roaster_name="Quo Coffee",
    website="https://www.quocoffee.com",
    description="Specialty coffee roaster on the Swedish west coast (Skärhamn, Tjörn) "
    "focused on traceable single-origin lots and the *west house-blend series; "
    "headless Framer storefront backed by Shopify",
    requires_api_key=True,
    currency="SEK",
    country="Sweden",
    status="available",
)
class QuoCoffeeScraper(ShopifyJsonScraper):
    """Scraper for Quo Coffee (quocoffee.com) using the Shopify products.json feed.

    Architecture: the public site is a headless Framer storefront whose product
    pages live at ``https://www.quocoffee.com/coffee/<shopify_product_id>``.
    Product discovery and stock status come from the Shopify backend feed at
    ``quocoffee.myshopify.com/collections/all/products.json`` (there is no
    working /products.json on the public domain), while extraction uses the
    public product pages, which server-render a structured spec sheet
    (Origin/Region/Producer/Farm/Variety/Roast/Process/Altitude, "Reminds us
    of" tasting notes, and About the Coffee / About the Producers sections)
    that the feed's ``body_html`` only carries in prose.

    Scrape shape: ``scrape_product_pages=True`` + ``use_optimized_mode=False``
    because the page genuinely carries fields the JSON lacks. To keep token
    cost down, ``preprocess_product_soup`` prunes the ~600 KB Framer page to
    just the purchase column and the product-detail wrapper (both marked with
    stable ``data-framer-name`` attributes) before the Shopify JSON context is
    injected.

    Currency: the feed geo-converts prices (SEK → EUR/USD seen from datacenter
    IPs), so every page fetch pins ``country=SE`` and the store currency is
    pinned to SEK.

    Limitation: the feed's 1kg variants carry a stale ``grams`` value (200g)
    — weights are derived from the variant titles by the AI extractor instead.
    """

    def __init__(self, api_key: str | None = None):
        """Initialize Quo Coffee scraper.

        Args:
            api_key: Google API key for Gemini. If None, will try environment variable.
        """
        super().__init__(
            roaster_name="Quo Coffee",
            base_url=_PUBLIC_SITE_BASE,
            products_json_urls=["https://quocoffee.myshopify.com/collections/all/products.json"],
            scrape_product_pages=True,
            cache_product_pages=False,
            rate_limit_delay=2.0,
            max_retries=3,
            timeout=30.0,
            use_optimized_mode=False,
        )

        # Pin the home-market currency: Shopify Markets serves geo-converted
        # prices to datacenter IPs. The country=SE param on the feed keeps the
        # catalogue itself in SEK; this makes SEK authoritative for the beans.
        self.store_currency = "SEK"
        self._currency_detected = True

        # The ``all`` collection mixes coffee with subscriptions, brewers,
        # filters and merch. The product_type filter in
        # _extract_product_urls_from_store keeps only Coffee; these handle
        # substrings catch the non-coffee stragglers (the *west subscription
        # is typed "Coffee" by the store) and the standard non-coffee set.
        self.exclude_slugs = [
            "subscription",
            "gift-card",
            "gift",
            "wholesale",
            "equipment",
            "brewing",
            "accessory",
            "merchandise",
            "aeropress",
            "filters",
            "fellow-opus",
            "timemore",
            "quo-cup",
            "tote",
            "xbloom",
        ]

        if api_key:
            from ..ai import CoffeeDataExtractor

            self.ai_extractor = CoffeeDataExtractor(api_key=api_key)

    async def _fetch_all_shopify_products(self, products_json_url: str) -> list[dict]:
        """Fetch all products from the products.json endpoint with the SE market pinned.

        Mirrors ``ShopifyJsonScraper._fetch_all_shopify_products`` but appends
        ``country=SE`` to each paginated request. Without it, the Shopify
        backend geo-converts prices for datacenter IPs (EUR/USD observed via a
        browser session) and the stamped prices would not be SEK.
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

    async def _extract_product_urls_from_store(self, store_url: str) -> list[str]:
        """Extract product URLs, keeping only whole-bean coffee.

        The public site's canonical product URL is
        ``https://www.quocoffee.com/coffee/<shopify_product_id>`` (no handle,
        no collection segment), so the URL is built from the product ID
        instead of the products.json base — the default
        ``{products.json base}/products/<handle>`` URLs are not served by the
        public site. The Shopify metadata and stock-status maps are keyed by
        the same canonical URL so enrichment and diffjson stock updates align.

        Returns:
            List of canonical product URLs
        """
        products = await self._fetch_all_shopify_products(store_url)
        found_urls = []

        for product in products:
            handle = product.get("handle")
            product_id = product.get("id")
            if not handle or not product_id:
                continue

            title = product.get("title", "") or ""
            product_type = (product.get("product_type") or "").strip().lower()

            # Coffee include-filter: Shopify product_type "Coffee", handle not
            # excluded (the *west subscription is typed "Coffee"), and a
            # coffee-looking title.
            if product_type != "coffee" or any(slug in handle for slug in self.exclude_slugs):
                logger.debug(f"Skipping non-coffee product: {handle} ({title!r})")
                continue

            # Canonical public-site URL form: /coffee/<product_id>.
            url = f"{_PUBLIC_SITE_BASE}/coffee/{product_id}"

            # Store metadata for later enrichment and stock status (keyed by
            # the same canonical URL used for extraction / stock updates).
            self._shopify_product_data[url] = product
            is_available = any(v.get("available", False) for v in product.get("variants", []))
            self._shopify_stock_status[url] = is_available

            # Final conservative gates; /coffee/<id> needs an explicit path
            # pattern since the base default only accepts /product(s)/ URLs.
            if self.is_coffee_product_url(url, required_path_patterns=["/coffee/"]) and self.is_coffee_product_name(
                title
            ):
                found_urls.append(url)

        # Dedup on the canonical URLs (a product could appear on several pages).
        return self.deduplicate_urls(found_urls)

    def preprocess_product_soup(self, soup: BeautifulSoup) -> BeautifulSoup:
        """Prune the Framer page to the product-relevant sections.

        The headless Framer storefront renders ~600 KB of layout/navigate/
        cart boilerplate per page. The bean-relevant content is server-rendered
        inside two stable containers: the purchase column (product name,
        country tag, "Reminds us of" tasting notes, variant selector) and the
        product-detail wrapper (About the Coffee, the Origin/Region/Producer/
        Farm/Variety/Roast/Process/Altitude spec list, About the Producers).
        Keeping only the first occurrence of each drops the duplicate
        breakpoint variants and the related-products listing.

        This runs before the Shopify product JSON context is injected, so
        prices/variants remain available to the AI extractor either way.
        """
        selectors = (
            '[data-framer-name="Purchase Column"]',
            '[data-framer-name="Product Detail Wrapper"]',
        )

        kept = []
        for selector in selectors:
            element = soup.select_one(selector)
            if element is not None:
                kept.append(element.extract())

        if not kept:
            logger.debug("Quo product-page prune found no Framer product containers; using full page")
            return soup

        pruned = BeautifulSoup("<html><body></body></html>", "lxml")
        for element in kept:
            pruned.body.append(element)

        logger.debug("Pruned Quo product page to %d Framer container(s)", len(kept))
        return pruned
