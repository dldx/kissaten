"""Unit tests for the Quo Coffee scraper (fixture-based, no network)."""

import json
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from kissaten.scrapers.quo_coffee import QuoCoffeeScraper
from kissaten.scrapers.registry import get_registry

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "quo_coffee_products.json"
PRODUCTS_JSON_URL = "https://quocoffee.myshopify.com/collections/all/products.json"


def _fixture_products() -> list[dict]:
    return json.loads(FIXTURE.read_text())["products"]


@pytest.fixture
def scraper():
    return QuoCoffeeScraper()


def test_registry_entry():
    info = get_registry().get_scraper_info("quo-coffee")
    assert info is not None
    assert info.roaster_name == "Quo Coffee"
    assert info.display_name == "Quo Coffee"
    assert info.website == "https://www.quocoffee.com"
    assert info.currency == "SEK"
    assert info.country == "Sweden"
    assert info.requires_api_key is True
    assert info.status == "available"


def test_roaster_name_matches_registry(scraper):
    assert scraper.roaster_name == "Quo Coffee"


@pytest.mark.asyncio
async def test_extracts_public_site_product_urls(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    # Canonical form is the public site's headless /coffee/<product_id> page,
    # not the myshopify /products/<handle> form and not a collection segment.
    assert all(u.startswith("https://www.quocoffee.com/coffee/") for u in urls)
    assert "https://www.quocoffee.com/coffee/8741916770467" in urls  # Chelbesa
    assert "https://www.quocoffee.com/coffee/15461299224739" in urls  # Monkaaba Decaf
    assert not any("myshopify.com" in u for u in urls)
    assert not any("/products/" in u for u in urls)


@pytest.mark.asyncio
async def test_only_coffee_products_are_discovered(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    # 9 coffee products in the fixture; brewers, filters, merch and the
    # subscription must all be excluded.
    assert len(urls) == 9
    assert not any("west-subscription" in u for u in urls)
    assert not any("aeropress" in u or "grinder" in u or "xbloom" in u for u in urls)
    assert not any("quo-cup" in u or "tote" in u for u in urls)


@pytest.mark.asyncio
async def test_shopify_metadata_and_stock_keyed_by_canonical_url(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    chelbesa = "https://www.quocoffee.com/coffee/8741916770467"
    assert chelbesa in scraper._shopify_product_data
    assert scraper._shopify_product_data[chelbesa]["title"] == "Chelbesa"
    # Chelbesa has available variants in the fixture.
    assert scraper._shopify_stock_status[chelbesa] is True


@pytest.mark.asyncio
async def test_sold_out_products_are_tracked(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    # A sold-out coffee (synthetic zero-availability variant) must still be
    # discovered and tracked as out-of-stock.
    products = _fixture_products()
    chelbesa_product = next(p for p in products if p["handle"] == "tabe-burka")
    sold_out = {
        **chelbesa_product,
        "variants": [{**v, "available": False} for v in chelbesa_product["variants"]],
    }
    products.append(sold_out)
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=products)

    await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    url = "https://www.quocoffee.com/coffee/8741916770467"
    assert url in scraper._shopify_stock_status
    assert scraper._shopify_stock_status[url] is False


@pytest.mark.asyncio
async def test_urls_are_deduplicated(scraper, mocker):
    products = _fixture_products()
    # Duplicate the Chelbesa entry as if it appeared twice in the feed.
    products.append(dict(products[4]))
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=products)

    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    assert urls.count("https://www.quocoffee.com/coffee/8741916770467") == 1


def test_home_currency_pinned(scraper):
    assert scraper.store_currency == "SEK"
    assert scraper._currency_detected is True


def test_scrape_shape():
    # The public pages carry structured spec fields the JSON lacks, so page
    # scraping is required; cache_product_pages stays off (no Playwright per
    # product) and optimized mode stays off (pruned page + injected JSON).
    assert QuoCoffeeScraper.__init__.__defaults__ is not None
    scraper = QuoCoffeeScraper()
    assert scraper.scrape_product_pages is True
    assert scraper.use_optimized_mode is False
    assert scraper.cache_product_pages is False


def test_preprocess_product_soup_prunes_framer_boilerplate(scraper):
    html = """
    <html><body>
      <div data-framer-name="Sections Wrapper">
        <nav>Menu Coffee Objects Learn</nav>
        <div data-framer-name="Product Section">
          <div data-framer-name="Purchase Column">
            <div data-framer-name="Product Name">Chelbesa</div>
            <div data-framer-name="Notes">Jasmine, Black Tea, Ripe Apricots</div>
          </div>
          <div data-framer-name="Product Detail Wrapper">
            <div data-framer-name="About the Coffee">About text</div>
            <div data-framer-name="Product Details">
              <div data-framer-name="Origin">Ethiopia</div>
              <div data-framer-name="Region">Uraga, Yirgacheffe</div>
              <div data-framer-name="Producer">476 small producers</div>
              <div data-framer-name="Farm">Chelbesa Smallholder Farms</div>
              <div data-framer-name="Variety">Heirloom (Dega &amp; Wolisho)</div>
              <div data-framer-name="Roast">Filter</div>
              <div data-framer-name="Process">Washed</div>
              <div data-framer-name="Altitude">2200 MaSL</div>
            </div>
            <div data-framer-name="About the Producers">Producers text</div>
          </div>
          <div data-framer-name="Product List Section">Related coffees listing</div>
        </div>
      </div>
      <footer>Cart Checkout Menu</footer>
    </body></html>
    """
    soup = BeautifulSoup(html, "lxml")

    pruned = scraper.preprocess_product_soup(soup)

    text = pruned.get_text(" ", strip=True)
    # Kept: purchase column + product detail content.
    assert "Chelbesa" in text
    assert "Jasmine, Black Tea, Ripe Apricots" in text
    assert "Ethiopia" in text
    assert "Uraga, Yirgacheffe" in text
    assert "476 small producers" in text
    assert "Heirloom (Dega & Wolisho)" in text
    assert "Washed" in text
    assert "2200 MaSL" in text
    assert "About the Producers" in text or "Producers text" in text
    # Dropped: nav, related-products listing, footer.
    assert "Related coffees listing" not in text
    assert "Cart Checkout Menu" not in text


def test_preprocess_product_soup_falls_back_to_full_page(scraper):
    soup = BeautifulSoup("<html><body><p>No framer containers here</p></body></html>", "lxml")

    pruned = scraper.preprocess_product_soup(soup)

    assert "No framer containers here" in pruned.get_text()
