"""Perky Blenders Coffee scraper implementation with AI-powered extraction."""

import logging
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from playwright.async_api import Page

from ..ai import CoffeeDataExtractor
from ..schemas import CoffeeBean
from .base import BaseScraper
from .registry import register_scraper

logger = logging.getLogger(__name__)

# Cafe24 lazy-loads the product detail images: the real URL sits in
# ``ec-data-src`` and is only copied to ``src`` once the image scrolls into view.
LAZY_IMAGE_SELECTOR = "img[ec-data-src]"

# Swap every lazy image to its real source and wait (bounded) for it to decode.
LOAD_LAZY_IMAGES_JS = """
async () => {
    const images = [...document.querySelectorAll('img[ec-data-src]')];
    images.forEach((img) => { img.src = img.getAttribute('ec-data-src'); });
    const decoded = Promise.all(images.map((img) => img.decode().catch(() => null)));
    await Promise.race([decoded, new Promise((resolve) => setTimeout(resolve, 15000))]);
}
"""

# Products whose first detail image is a generic intro rather than the spec
# sheet; these need the whole page to be legible.
FULL_PAGE_PATTERNS = ["drip-bag"]


@register_scraper(
    name="aery-coffee",
    display_name="Aery Coffee",
    roaster_name="Aery Coffee",
    website="https://aerycoffee.com",
    description="Specialty coffee roaster based in South Korea",
    requires_api_key=True,
    currency="KRW",
    country="South Korea",
    status="available",
)
class AeryCoffeeScraper(BaseScraper):
    """Scraper for Aery Coffee with AI-powered extraction."""

    def __init__(self, api_key: str | None = None):
        """Initialize Aery Coffee scraper.

        Args:
            api_key: Google API key for Gemini. If None, will try environment variable.
        """
        super().__init__(
            roaster_name="Aery Coffee",
            base_url="https://aerycoffee.com",
            rate_limit_delay=2.0,  # Be respectful with rate limiting
            max_retries=3,
            timeout=30.0,
        )

        # Initialize AI extractor
        self.ai_extractor = CoffeeDataExtractor(api_key=api_key)

        # Image to hand to the AI extractor, keyed by product URL. Set just
        # before extraction and consumed by take_screenshot().
        self._extraction_images: dict[str, bytes] = {}

    async def get_store_urls(self) -> list[str]:
        """Get store URLs to scrape.

        Returns:
            List containing the coffee category URL
        """
        return ["https://aerycoffee.com/category/shop/67/"]

    async def _scrape_new_products(self, product_urls: list[str]) -> list[CoffeeBean]:
        """Scrape new products using full AI extraction.

        Args:
            product_urls: List of URLs for new products

        Returns:
            List of newly scraped CoffeeBean objects
        """
        if not product_urls:
            return []

        # Create a function that returns the product URLs for the AI extraction
        async def get_new_product_urls(store_url: str) -> list[str]:
            return product_urls

        return await self.scrape_with_ai_extraction(
            extract_product_urls_function=get_new_product_urls,
            ai_extractor=self.ai_extractor,
            use_playwright=False,
            use_optimized_mode=True,
        )

    @staticmethod
    def _get_spec_image_url(soup: BeautifulSoup, product_url: str) -> str | None:
        """Find the image holding the bean's specs and description.

        Args:
            soup: Parsed product page
            product_url: URL of the product page

        Returns:
            Absolute image URL, or None if the page needs a full screenshot
        """
        if any(pattern in product_url for pattern in FULL_PAGE_PATTERNS):
            return None
        # The spec sheet comes first; the images after it are the same "about
        # aery" and brewing guide panels on every product.
        image = soup.select_one(LAZY_IMAGE_SELECTOR)
        if not image or not image["ec-data-src"].strip():
            return None
        return urljoin(product_url, image["ec-data-src"].strip())

    async def _fetch_spec_image(self, soup: BeautifulSoup, product_url: str) -> bytes | None:
        """Download the spec image for a product page.

        Args:
            soup: Parsed product page
            product_url: URL of the product page

        Returns:
            Image bytes, or None if there is no spec image or it can't be fetched
        """
        image_url = self._get_spec_image_url(soup, product_url)
        if not image_url:
            return None
        try:
            response = await self.client.get(image_url)
            response.raise_for_status()
        except Exception as e:
            logger.warning(f"Failed to download spec image {image_url}: {e}")
            return None
        if not response.headers.get("content-type", "").startswith("image/"):
            logger.warning(f"Spec image {image_url} is not an image")
            return None
        return response.content

    async def take_screenshot(self, url: str, full_page: bool = True) -> bytes | None:
        """Take a screenshot with the lazy-loaded product detail images visible.

        During extraction this returns the product's spec image instead, when
        one was found: it is read more accurately than the whole page.

        Args:
            url: URL to take screenshot of
            full_page: Whether to take a full page screenshot or just viewport

        Returns:
            Image bytes or None if failed
        """
        if url in self._extraction_images:
            return self._extraction_images.pop(url)
        if "/product/" not in url:
            return await super().take_screenshot(url, full_page)

        browser = await self._get_browser()
        page: Page = await browser.new_page()
        try:
            await page.set_extra_http_headers({**self.headers, **self.get_signed_headers(url)})
            response = await page.goto(url, timeout=self.timeout * 1000, wait_until="domcontentloaded")
            if not response or not response.ok:
                raise Exception(f"Failed to load page: {response.status if response else 'No response'}")
            await page.wait_for_timeout(2000)
            await page.evaluate(LOAD_LAZY_IMAGES_JS)
            return await page.screenshot(full_page=full_page, type="png")
        except Exception as e:
            logger.error(f"Failed to take screenshot of {url}: {e}")
            return None
        finally:
            await page.close()

    async def _extract_bean_with_ai(
        self,
        ai_extractor,
        soup: BeautifulSoup,
        product_url: str,
        use_optimized_mode: bool = True,
        translate_to_english: bool = False,
    ) -> CoffeeBean | None:
        """Extract a bean from the product's spec image.

        Origin, altitude, process, tasting notes and description only exist
        inside an image. Given the HTML alone the model invents them, so a
        product with no readable image is skipped and retried on the next run.

        Args:
            ai_extractor: AI extractor instance
            soup: Parsed product page
            product_url: URL of the product page
            use_optimized_mode: Ignored; extraction always uses an image
            translate_to_english: Whether to translate results to English

        Returns:
            CoffeeBean object or None if extraction fails
        """
        image = await self._fetch_spec_image(soup, product_url) or await self.take_screenshot(product_url)
        if not image:
            logger.warning(f"No product image available for {product_url}, skipping extraction")
            return None

        self._extraction_images[product_url] = image
        try:
            return await super()._extract_bean_with_ai(
                ai_extractor,
                soup,
                product_url,
                use_optimized_mode=True,
                translate_to_english=translate_to_english,
            )
        finally:
            self._extraction_images.pop(product_url, None)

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

        # Extract all product URLs using the base class method
        all_product_url_el = soup.select('a[href*="/product/"][spec="prd_brand"]')
        all_product_urls = []
        for el in all_product_url_el:
            if not el.parent.parent.select("img[src*='soldout']"):
                # Some hrefs contain stray tabs/newlines. They are dropped when the
                # bean URL is validated, so keeping them here would make the
                # product look new (and its saved bean out of stock) on every run.
                all_product_urls.append(re.sub(r"[\t\r\n]", "", el["href"]).strip())

        excluded_pattern = ["brew-bag", "ufo-dripper"]

        # Filter coffee products using base class method
        coffee_urls = []
        for url in all_product_urls:
            if self.is_coffee_product_url(url, required_path_patterns=["/product/"]) and not any(
                pattern in url for pattern in excluded_pattern
            ):
                coffee_urls.append(f"https://aerycoffee.com{url}")

        logger.info(f"Found {len(coffee_urls)} coffee product URLs out of {len(all_product_urls)} total products")
        return coffee_urls

    def postprocess_extracted_bean(self, bean: CoffeeBean) -> CoffeeBean | None:
        bean.currency = "USD"
        self.default_currency = "USD"
        return super().postprocess_extracted_bean(bean)
