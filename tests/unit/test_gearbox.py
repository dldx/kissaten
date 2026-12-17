"""Unit tests for the Gearbox Coffee Roasters scraper (fixture-based, no network).

Gearbox Coffee Roasters (gearboxcoffeeroasters.coffee, Borgo San Lorenzo,
Florence, Italy) runs a WordPress/WooCommerce storefront. The shop listing
is a single server-rendered page at ``/en/negozio/`` (no pagination) whose
product cards are ``li.product`` elements carrying WooCommerce stock-status
classes (``instock`` / ``outofstock``). Product detail URLs keep the Italian
permalink segment ``/prodotto/`` even on the English locale.

The fixture is a trimmed copy of the real listing with an extra out-of-stock
card and a non-coffee card to exercise the filters.
"""

from pathlib import Path

from bs4 import BeautifulSoup

from kissaten.schemas import CoffeeBean
from kissaten.scrapers.gearbox import GearboxScraper
from kissaten.scrapers.registry import get_registry

FIXTURES = Path(__file__).parent.parent / "fixtures"
SHOP_URL = "https://gearboxcoffeeroasters.coffee/en/negozio/"


def _make_scraper() -> GearboxScraper:
    # api_key is only stored on the extractor; no network is touched here.
    return GearboxScraper(api_key="test-api-key")


def _shop_soup() -> BeautifulSoup:
    return BeautifulSoup((FIXTURES / "gearbox_shop.html").read_text(), "lxml")


def test_registry_entry():
    info = get_registry().get_scraper_info("gearbox")
    assert info is not None
    assert info.roaster_name == "Gearbox Coffee Roasters"
    assert info.display_name == "Gearbox Coffee Roasters"
    assert info.website == "https://gearboxcoffeeroasters.coffee"
    assert info.currency == "EUR"
    assert info.country == "Italy"
    assert info.requires_api_key is True
    assert info.status == "available"


def test_roaster_name_matches_registry():
    scraper = _make_scraper()
    assert scraper.roaster_name == "Gearbox Coffee Roasters"


def test_currency_pinned_in_postprocess():
    # BaseScraper resolves default_currency via the registry CLI name, so a
    # WooCommerce page without og:price:currency meta falls back to GBP before
    # the AI extractor runs (known base-class quirk). The postprocess hook
    # pins the authoritative EUR afterwards.
    scraper = _make_scraper()
    bean = CoffeeBean(
        name="Test Bean",
        roaster=scraper.roaster_name,
        url="https://gearboxcoffeeroasters.coffee/en/prodotto/test/",
        origins=[],
        price_options=[],
        price=18.0,
        currency="GBP",
    )
    result = scraper.postprocess_extracted_bean(bean)
    assert result is bean
    assert bean.currency == "EUR"


async def test_store_urls():
    scraper = _make_scraper()
    assert await scraper.get_store_urls() == [SHOP_URL]


async def test_extracts_in_stock_product_urls(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch(url, **kwargs):
        return _shop_soup()

    monkeypatch.setattr(scraper, "fetch_page", fake_fetch)
    urls = await scraper._extract_product_urls_from_store(SHOP_URL)

    assert urls == [
        "https://gearboxcoffeeroasters.coffee/en/prodotto/racing-santa-2026-christmas-blend/",
        "https://gearboxcoffeeroasters.coffee/en/prodotto/costa-rica-volcan-azul/",
        "https://gearboxcoffeeroasters.coffee/en/prodotto/ethiopia-raro-boda/",
        "https://gearboxcoffeeroasters.coffee/en/prodotto/ethiopia-gutiti/",
    ]


async def test_out_of_stock_products_are_skipped(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch(url, **kwargs):
        return _shop_soup()

    monkeypatch.setattr(scraper, "fetch_page", fake_fetch)
    urls = await scraper._extract_product_urls_from_store(SHOP_URL)

    # The outofstock li.product card (KENYA GATHIRU INI) must be filtered
    # before the coffee-URL check so it never leaks past the stock check.
    assert "https://gearboxcoffeeroasters.coffee/en/prodotto/kenya-gathiru-ini/" not in urls


async def test_non_coffee_products_are_excluded(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch(url, **kwargs):
        return _shop_soup()

    monkeypatch.setattr(scraper, "fetch_page", fake_fetch)
    urls = await scraper._extract_product_urls_from_store(SHOP_URL)

    # Equipment product (Hario V60 dripper) filtered by the base excluded
    # URL patterns.
    assert "https://gearboxcoffeeroasters.coffee/en/prodotto/hario-v60-dripper/" not in urls
    assert not any("grinder" in u or "gift-card" in u for u in urls)


async def test_failed_listing_fetch_returns_empty(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch(url, **kwargs):
        return None

    monkeypatch.setattr(scraper, "fetch_page", fake_fetch)
    urls = await scraper._extract_product_urls_from_store(SHOP_URL)

    assert urls == []


async def test_fetch_page_narrows_product_detail_pages(monkeypatch):
    scraper = _make_scraper()

    product_html = """
    <html><head><meta property="og:image" content="https://gearboxcoffeeroasters.coffee/wp-content/uploads/img.jpg"></head>
    <body>
      <nav>Menu Home Shop About Contact</nav>
      <div class="entry-content">
        <div class="product">
          <h1 class="product_title">ETHIOPIA GUTITI</h1>
          <div class="summary">ETHIOPIA GUTITI € 18,00 Region: Banko (Yirgacheffe)</div>
        </div>
      </div>
      <footer>Footer links</footer>
    </body></html>
    """
    soup = BeautifulSoup(product_html, "lxml")
    product_url = "https://gearboxcoffeeroasters.coffee/en/prodotto/ethiopia-gutiti/"

    async def fake_base_fetch(self, url, **kwargs):
        return soup

    import kissaten.scrapers.base as base_module

    monkeypatch.setattr(base_module.BaseScraper, "fetch_page", fake_base_fetch)

    narrowed = await scraper.fetch_page(product_url)
    text = narrowed.get_text(" ", strip=True)
    assert "ETHIOPIA GUTITI" in text
    assert "Menu Home Shop" not in text
    assert "Footer links" not in text


async def test_fetch_page_leaves_listing_pages_untouched(monkeypatch):
    scraper = _make_scraper()

    soup = BeautifulSoup("<html><body><ul class='products'><li class='product'>X</li></ul></body></html>", "lxml")

    async def fake_base_fetch(self, url, **kwargs):
        return soup

    import kissaten.scrapers.base as base_module

    monkeypatch.setattr(base_module.BaseScraper, "fetch_page", fake_base_fetch)

    result = await scraper.fetch_page(SHOP_URL)
    assert result is soup
