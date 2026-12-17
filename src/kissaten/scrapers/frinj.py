"""Frinj Coffee scraper implementation with Shopify JSON extraction.

Frinj (frinjcoffee.com) grows and roasts coffee on small farms in Southern
California. The coffee catalogue lives in the curated
``/collections/roasted-coffee-1`` collection; the storefront serves product
pages at the canonical ``/products/<handle>`` form (no collection segment).

Bean details (varietal, processing method, tasting notes, region) are rendered
in collapsible accordion rows on the product page and are *not* present in the
products.json payload, so product pages are fetched and pruned down to the
collapsible-rows section before AI extraction (token-efficient: the AI sees
only the accordion content plus the injected Shopify JSON context).
"""

import logging
import re

from bs4 import BeautifulSoup

from . import _curl_http as httpx
from .base import WebBotAuth
from .registry import register_scraper
from .shopify_base import ShopifyJsonScraper

logger = logging.getLogger(__name__)


@register_scraper(
    name="frinj",
    display_name="Frinj",
    roaster_name="Frinj",
    website="https://frinjcoffee.com",
    description="Southern California coffee grower-producer farming rare "
    "varietals around Fallbrook and roasting them in small lots",
    requires_api_key=True,
    currency="USD",
    country="United States",
    status="available",
)
class FrinjScraper(ShopifyJsonScraper):
    """Scraper for Frinj (frinjcoffee.com) using Shopify products.json."""

    def __init__(self, api_key: str | None = None):
        """Initialize Frinj scraper.

        Args:
            api_key: Google API key for Gemini. If None, will try environment variable.
        """
        super().__init__(
            roaster_name="Frinj",
            base_url="https://frinjcoffee.com",
            products_json_urls=["https://frinjcoffee.com/collections/roasted-coffee-1/products.json"],
            scrape_product_pages=True,
            cache_product_pages=True,
            rate_limit_delay=2.0,
            max_retries=3,
            timeout=30.0,
            use_optimized_mode=False,
        )

        # frinjcoffee.com sits behind Cloudflare, which 403s curl_cffi's default
        # libcurl TLS fingerprint (and 429s it on the JSON endpoints), while the
        # "chrome" impersonation profile negotiates successfully — verified live
        # against both products.json and product pages. Rebuild the client with
        # that profile, preserving headers/auth/proxy (same idiom as alema.py).
        proxy_url = self.https_proxy or self.http_proxy
        client_kwargs: dict = {
            "headers": self.headers,
            "timeout": self.timeout,
            "auth": WebBotAuth(self),
            "impersonate": "chrome",
        }
        if proxy_url:
            client_kwargs["proxy"] = proxy_url
        self.client = httpx.AsyncClient(**client_kwargs)

        # Pin the home-market currency: Shopify Markets can geo-convert prices
        # for datacenter IPs. The store's primary market is USD (verified live
        # from a non-US IP); force it and skip the detection pass.
        self.store_currency = "USD"
        self._currency_detected = True

        # The curated roasted-coffee-1 collection holds only beans plus a
        # subscription and single-serve steeped bags; exclude those by handle
        # substring. Values are never hardcoded into bean fields.
        self.exclude_slugs = [
            "subscription",
            "varietal-of-the-month",  # VARIETAL OF THE MONTH SUBSCRIPTION
            "single-serve",  # steeped bags
            "instant",
            "gift-card",
            "gift",
            "wholesale",
            "equipment",
            "brewing",
            "accessory",
            "merchandise",
        ]

        if api_key:
            from ..ai import CoffeeDataExtractor

            self.ai_extractor = CoffeeDataExtractor(api_key=api_key)

    def preprocess_product_url(self, url: str) -> str:
        """Strip the collection segment to match Frinj's canonical product URLs.

        ShopifyJsonScraper builds product URLs from the products.json base
        (``/collections/roasted-coffee-1/products/<handle>``), but the site
        serves its product pages at ``/products/<handle>`` (verified via the
        product pages' og:url tags).
        """
        return re.sub(r"/collections/[^/]+/products/", "/products/", url)

    def preprocess_product_soup(self, soup: BeautifulSoup) -> BeautifulSoup:
        """Prune the product page down to the collapsible detail rows.

        Varietal, processing method, tasting notes, and region live in
        statically-rendered ``div.collapsible-rows--root`` accordion sections
        (the content is present in the HTML even though the rows are visually
        collapsed, so no Playwright interaction is needed). Everything else on
        the page is marketing chrome the injected Shopify JSON already covers.

        We build a new minimal soup WITH a body: ShopifyJsonScraper injects the
        Shopify JSON context (name/price/variants) at the top of ``soup.body``
        AFTER this hook returns, so keeping a valid body preserves that data.
        """
        section = soup.select_one("div.collapsible-rows--root")
        if not section:
            return soup

        minimal = BeautifulSoup("<html><head></head><body></body></html>", "html.parser")
        minimal.body.append(section)
        return minimal
