"""Unit tests for the Aery Coffee scraper (no network)."""

import pytest
from bs4 import BeautifulSoup

from kissaten.cache.page_cache import page_cache_filename
from kissaten.schemas import CoffeeBean
from kissaten.schemas.coffee_bean import Bean
from kissaten.scrapers.aery_coffee import AeryCoffeeScraper
from kissaten.scrapers.base import BaseScraper

PRODUCT_URL = "https://aerycoffee.com/product/panama-mil-cumbres/263/category/67/display/1/"
DRIP_BAG_URL = "https://aerycoffee.com/product/drip-bag-ethiopia-mewa/106/category/67/display/1/"
SPEC_IMAGE = b"\x89PNG spec"
SCREENSHOT = b"\x89PNG screenshot"

PRODUCT_HTML = """
<html><body>
  <img src="//cdn.example.com/product/big/box.jpg">
  <div id="prdDetail"><div class="cont">
    <img ec-data-src="//cdn.example.com/NNEditor/spec.png">
    <img ec-data-src="//cdn.example.com/NNEditor/about-aery.png">
  </div></div>
</body></html>
"""


def _listing_item(href: str, sold_out: bool = False) -> str:
    badge = '<img src="/icons/soldout.png">' if sold_out else ""
    return f'<li><div><a href="{href}" spec="prd_brand">Bean</a></div>{badge}</li>'


class _FakeResponse:
    def __init__(self, content: bytes, content_type: str):
        self.content = content
        self.headers = {"content-type": content_type}

    def raise_for_status(self):
        pass


class _FakeClient:
    """Stand-in for the httpx client that records the requested URLs."""

    def __init__(self, content: bytes = SPEC_IMAGE, content_type: str = "image/png", error: Exception | None = None):
        self.requested: list[str] = []
        self._response = _FakeResponse(content, content_type)
        self._error = error

    async def get(self, url):
        self.requested.append(url)
        if self._error:
            raise self._error
        return self._response


class _FakeExtractor:
    """Records the image passed for extraction and returns a fixed bean."""

    def __init__(self):
        self.calls: list[tuple[bytes | None, bool]] = []

    async def extract_coffee_data(
        self, html_content, product_url, screenshot_bytes=None, use_optimized_mode=False, default_currency="GBP"
    ):
        self.calls.append((screenshot_bytes, use_optimized_mode))
        return CoffeeBean(
            name="Mil Cumbres",
            roaster="Aery Coffee",
            url=product_url,
            origins=[Bean(country="PA")],
            price=50.0,
            price_options=[],
            currency="KRW",
        )


@pytest.fixture
def scraper(monkeypatch) -> AeryCoffeeScraper:
    scraper = AeryCoffeeScraper(api_key="test-api-key")

    async def fake_page_screenshot(url, full_page=True):
        # Same contract as the real method, minus the browser.
        return scraper._extraction_images.pop(url, SCREENSHOT)

    monkeypatch.setattr(scraper, "take_screenshot", fake_page_screenshot)
    return scraper


def _soup(html: str = PRODUCT_HTML) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


async def test_extraction_uses_the_spec_image(scraper):
    scraper.client = _FakeClient()
    extractor = _FakeExtractor()

    bean = await scraper._extract_bean_with_ai(extractor, _soup(), PRODUCT_URL)

    assert scraper.client.requested == ["https://cdn.example.com/NNEditor/spec.png"]
    assert extractor.calls == [(SPEC_IMAGE, True)]
    assert bean.currency == "USD"
    assert scraper._extraction_images == {}


@pytest.mark.parametrize(
    "client",
    [
        _FakeClient(error=RuntimeError("404")),
        _FakeClient(content=b"<html>not found</html>", content_type="text/html"),
    ],
)
async def test_extraction_falls_back_to_screenshot_when_image_fails(scraper, client):
    scraper.client = client
    extractor = _FakeExtractor()

    await scraper._extract_bean_with_ai(extractor, _soup(), PRODUCT_URL)

    assert extractor.calls == [(SCREENSHOT, True)]


async def test_drip_bags_and_pages_without_detail_images_use_the_screenshot(scraper):
    scraper.client = _FakeClient()
    extractor = _FakeExtractor()

    await scraper._extract_bean_with_ai(extractor, _soup(), DRIP_BAG_URL)
    await scraper._extract_bean_with_ai(extractor, _soup("<html><body></body></html>"), PRODUCT_URL)

    assert scraper.client.requested == []
    assert extractor.calls == [(SCREENSHOT, True), (SCREENSHOT, True)]


async def test_product_is_skipped_when_no_image_is_available(scraper, monkeypatch):
    async def no_screenshot(url, full_page=True):
        return None

    monkeypatch.setattr(scraper, "take_screenshot", no_screenshot)
    scraper.client = _FakeClient(error=RuntimeError("timeout"))
    extractor = _FakeExtractor()

    assert await scraper._extract_bean_with_ai(extractor, _soup(), PRODUCT_URL) is None
    assert extractor.calls == []


async def test_take_screenshot_serves_the_extraction_image_once():
    scraper = AeryCoffeeScraper(api_key="test-api-key")
    scraper._extraction_images[PRODUCT_URL] = SPEC_IMAGE

    assert await scraper.take_screenshot(PRODUCT_URL) == SPEC_IMAGE
    assert scraper._extraction_images == {}


async def test_listing_pages_use_the_base_screenshot(monkeypatch):
    async def base_screenshot(self, url, full_page=True):
        return b"base"

    monkeypatch.setattr(BaseScraper, "take_screenshot", base_screenshot)
    scraper = AeryCoffeeScraper(api_key="test-api-key")

    assert await scraper.take_screenshot("https://aerycoffee.com/category/shop/67/") == b"base"


async def test_listing_urls_are_cleaned_and_match_saved_beans(scraper, monkeypatch):
    listing = BeautifulSoup(
        "<ul>"
        + _listing_item("/product/ethiopia-niguse-nare\tmurago-natural/261/category/67/display/1/")
        + _listing_item("/product/panama-sold-out/1/category/67/display/1/", sold_out=True)
        + _listing_item("/product/ufo-dripper-v3/177/category/67/display/1/")
        + "</ul>",
        "lxml",
    )

    async def fake_fetch_page(url, *args, **kwargs):
        return listing

    monkeypatch.setattr(scraper, "fetch_page", fake_fetch_page)

    urls = await scraper._extract_product_urls_from_store("https://aerycoffee.com/category/shop/67/")

    assert urls == ["https://aerycoffee.com/product/ethiopia-niguse-naremurago-natural/261/category/67/display/1/"]
    saved = CoffeeBean(
        name="Niguse", roaster="Aery Coffee", url=urls[0], origins=[Bean(country="ET")], price_options=[]
    )
    assert str(saved.url) == urls[0]


def test_products_get_distinct_cache_filenames():
    assert page_cache_filename(PRODUCT_URL) == "panama-mil-cumbres_263.tar.gz"
    assert page_cache_filename(DRIP_BAG_URL) == "drip-bag-ethiopia-mewa_106.tar.gz"
    # The listing page keeps its existing name.
    assert page_cache_filename("https://aerycoffee.com/category/shop/67/") == "67.tar.gz"
