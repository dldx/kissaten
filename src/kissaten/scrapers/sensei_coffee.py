"""Sensei Coffee scraper implementation with Shopify JSON extraction."""

import logging

from .registry import register_scraper
from .shopify_base import ShopifyJsonScraper

logger = logging.getLogger(__name__)


@register_scraper(
    name="sensei-coffee",
    display_name="Sensei Coffee",
    roaster_name="Sensei Coffee",
    website="https://sensei.coffee",
    description="Copenhagen-based specialty coffee roaster focused on competition-grade "
    "single origin coffees with full traceability from farm to cup",
    requires_api_key=True,
    currency="DKK",
    country="Denmark",
    status="available",
)
class SenseiCoffeeScraper(ShopifyJsonScraper):
    """Scraper for Sensei Coffee (sensei.coffee) using Shopify products.json."""

    def __init__(self, api_key: str | None = None):
        """Initialize Sensei Coffee scraper.

        Args:
            api_key: Google API key for Gemini. If None, will try environment variable.
        """
        super().__init__(
            roaster_name="Sensei Coffee",
            base_url="https://sensei.coffee",
            products_json_urls=["https://sensei.coffee/collections/coffee-beans/products.json"],
            scrape_product_pages=False,
            cache_product_pages=False,
            rate_limit_delay=2.0,
            max_retries=3,
            timeout=30.0,
            use_optimized_mode=True,
        )

        # The "coffee-beans" ("Current Offerings") collection is curated to
        # coffee only, but keep guards for the subscription/membership
        # products that live in /collections/all.
        self.exclude_slugs = [
            "subscription",
            "membership",
            "gift-card",
            "gift",
            "wholesale",
            "equipment",
            "brewing",
            "accessory",
            "merchandise",
            "apparel",
            "mug",
            "tumbler",
        ]

        # Currency geolocation guard (Shopify Markets): the storefront can
        # present converted prices (EUR was observed from a non-DK IP), but
        # products.json and the collection page both report DKK at rate 1.0
        # (the home currency). Pin it so a geo-converted value can never win.
        self.store_currency = "DKK"
        self._currency_detected = True

        if api_key:
            from ..ai import CoffeeDataExtractor

            self.ai_extractor = CoffeeDataExtractor(api_key=api_key)

    def preprocess_product_url(self, url: str) -> str:
        """Standardize product URLs to the site's canonical no-collection form.

        The storefront links products as ``/products/<handle>`` while the
        products.json base builds ``/collections/coffee-beans/products/<handle>``.
        Historical data and the site's own links use the short form.
        """
        if "/products/" in url:
            handle = url.split("/products/")[-1]
            return f"{self.base_url}/products/{handle}"
        return url
