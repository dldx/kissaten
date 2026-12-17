"""Gearbox Coffee Roasters scraper implementation with AI-powered extraction (WooCommerce)."""

import logging

from bs4 import BeautifulSoup, Tag

from ..ai import CoffeeDataExtractor
from ..schemas import CoffeeBean
from .base import BaseScraper
from .registry import register_scraper

logger = logging.getLogger(__name__)


@register_scraper(
    name="gearbox",
    display_name="Gearbox Coffee Roasters",
    roaster_name="Gearbox Coffee Roasters",
    website="https://gearboxcoffeeroasters.coffee",
    description="Specialty coffee roaster based in Borgo San Lorenzo, Florence, Italy (WooCommerce).",
    requires_api_key=True,
    currency="EUR",  # Prices are shown in euro (€) on the storefront
    country="Italy",
    status="available",
)
class GearboxScraper(BaseScraper):
    """Scraper for Gearbox Coffee Roasters (gearboxcoffeeroasters.coffee).

    WordPress/WooCommerce storefront with a single server-rendered shop
    listing at ``/en/negozio/`` (no pagination). Product detail URLs use the
    Italian permalink segment ``/prodotto/`` even on the English locale, e.g.
    ``https://gearboxcoffeeroasters.coffee/en/prodotto/ethiopia-gutiti/``.
    """

    def __init__(self, api_key: str | None = None):
        """Initialize Gearbox Coffee Roasters scraper.

        Args:
            api_key: Google API key for Gemini. If None, will try environment variable.
        """
        super().__init__(
            roaster_name="Gearbox Coffee Roasters",
            base_url="https://gearboxcoffeeroasters.coffee",
            rate_limit_delay=2.0,
            max_retries=3,
            timeout=30.0,
        )

        self.ai_extractor = CoffeeDataExtractor(api_key=api_key)

    async def get_store_urls(self) -> list[str]:
        """Get store URLs to scrape.

        Returns:
            List containing the English shop listing URL. The listing is
            server-rendered WooCommerce with no pagination, so a single URL
            covers the whole catalogue.
        """
        return ["https://gearboxcoffeeroasters.coffee/en/negozio/"]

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

        return await self.scrape_with_ai_extraction(
            extract_product_urls_function=get_new_product_urls,
            ai_extractor=self.ai_extractor,
            use_playwright=False,  # Server-rendered WooCommerce; httpx is enough
            use_optimized_mode=False,
            translate_to_english=False,  # English locale pages are scraped
        )

    async def fetch_page(self, *args, **kwargs) -> BeautifulSoup | Tag | None:
        """Fetch a page and narrow product detail pages to the WooCommerce product container.

        Gearbox product pages embed all useful content (gallery, summary with
        price/tasting notes/origin specs, add-to-cart) inside a single
        ``div.product``. Narrowing the soup to that container strips the
        header, footer, menus and unrelated markup before the HTML is sent to
        the AI extractor, which reduces token noise without information loss.
        The base class records the page's og:image at raw-fetch time (before
        narrowing), so image backfill still works.

        Args:
            *args: Positional arguments forwarded to the base fetch_page.
            **kwargs: Keyword arguments forwarded to the base fetch_page.

        Returns:
            BeautifulSoup object (narrowed for product pages) or None if fetch failed.
        """
        url = kwargs.get("url") or (args[0] if args else "")
        try:
            soup = await super().fetch_page(*args, **kwargs)
            # Only narrow product detail pages, leave listing pages untouched
            if "/prodotto/" not in (url or ""):
                return soup
            if soup is None:
                return None
            product_el = soup.select("div.product")
            if len(product_el) == 1:
                logger.debug(f"Narrowed soup to div.product for {url}")
                return product_el[0]
            logger.warning(f"Expected 1 div.product for {url}, found {len(product_el)}")
            return soup
        except Exception as e:
            logger.error(f"Error fetching page {url}: {e}")
            return None

    # Sold-out detection: WooCommerce stock-status class on the li.product card.
    # The shop listing marks each card with ``instock`` or ``outofstock``; we
    # skip any card carrying the out-of-stock class before applying
    # is_coffee_product_url filtering, so excluded products don't leak past
    # the stock check.
    async def _extract_product_urls_from_store(self, store_url: str) -> list[str]:
        """Extract product URLs from the shop listing, filtering sold-out items.

        Args:
            store_url: URL of the shop listing page

        Returns:
            List of in-stock product URLs
        """
        soup = await self.fetch_page(store_url, use_playwright=False)
        if not soup:
            return []

        product_urls: list[str] = []
        seen: set[str] = set()

        for card in soup.select("li.product"):
            link = card.select_one('a[href*="/prodotto/"]')
            if not link:
                continue
            href = link.get("href")
            if not href or not isinstance(href, str):
                continue

            # Strip query string and fragment; resolve to absolute URL
            full_url = self.resolve_url(href.split("?")[0].split("#")[0])

            # Skip sold-out products before URL-pattern filtering
            classes = card.get("class") or []
            if any(cls in ("outofstock", "out-of-stock") for cls in classes):
                logger.debug(f"Skipping sold-out product: {full_url}")
                continue

            # Apply standard coffee-product URL filtering (/prodotto/ path pattern)
            if not self.is_coffee_product_url(full_url, required_path_patterns=["/prodotto/"]):
                continue

            if full_url not in seen:
                seen.add(full_url)
                product_urls.append(full_url)

        logger.info(f"Found {len(product_urls)} in-stock product URLs from {store_url}")
        return product_urls

    def postprocess_extracted_bean(self, bean: CoffeeBean) -> CoffeeBean | None:
        """Pin the currency to EUR (the storefront always prices in euro)."""
        bean.currency = "EUR"
        return super().postprocess_extracted_bean(bean)
