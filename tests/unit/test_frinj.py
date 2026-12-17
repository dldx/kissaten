"""Unit tests for the Frinj Shopify scraper (fixture-based, no network).

The products.json fixture is a trimmed copy of the store's real payload; the
product-page fixture is a trimmed copy of a real product page carrying the
statically-rendered collapsible detail rows.
"""

import json
from pathlib import Path

import pytest

# Importing the module registers the scraper with the global registry.
import kissaten.scrapers.frinj  # noqa: F401
from kissaten.scrapers.frinj import FrinjScraper
from kissaten.scrapers.registry import get_registry

FIXTURES = Path(__file__).parent.parent / "fixtures"

STORE_URL = "https://frinjcoffee.com/collections/roasted-coffee-1/products.json"


@pytest.fixture
def scraper(monkeypatch):
    from kissaten import ai as ai_module

    # Avoid constructing a real AI extractor (needs an API key + Agent).
    monkeypatch.setattr(ai_module, "CoffeeDataExtractor", lambda api_key=None: None)
    return FrinjScraper()


def _fixture_products() -> list[dict]:
    data = json.loads((FIXTURES / "frinj_products.json").read_text())
    return data["products"]


class TestRegistry:
    def test_registered_with_expected_metadata(self):
        info = get_registry().get_scraper_info("frinj")
        assert info is not None
        assert info.name == "frinj"
        assert info.display_name == "Frinj"
        assert info.roaster_name == "Frinj"
        assert info.currency == "USD"
        assert info.country == "United States"
        assert info.website == "https://frinjcoffee.com"
        assert info.requires_api_key is True
        assert info.status == "available"

    def test_roaster_name_matches_registry(self, scraper):
        """super().__init__ roaster_name must byte-match @register_scraper."""
        info = get_registry().get_scraper_info("frinj")
        assert scraper.roaster_name == info.roaster_name == "Frinj"


class TestScraperConfig:
    def test_currency_pinned_to_usd(self, scraper):
        assert scraper.store_currency == "USD"
        assert scraper._currency_detected is True

    def test_product_pages_scraped_for_accordion_details(self, scraper):
        """Varietal/process/tasting notes/region live in page accordions, not JSON."""
        assert scraper.scrape_product_pages is True
        assert scraper.use_optimized_mode is False

    @pytest.mark.asyncio
    async def test_products_json_url_uses_curated_collection(self, scraper):
        assert scraper.products_json_urls == [
            "https://frinjcoffee.com/collections/roasted-coffee-1/products.json"
        ]
        assert await scraper.get_store_urls() == scraper.products_json_urls


class TestUrlCanonicalization:
    def test_collection_prefixed_url_canonicalized(self, scraper):
        url = "https://frinjcoffee.com/collections/roasted-coffee-1/products/soaring-hill-grove-traditional-washed-geisha"
        assert (
            scraper.preprocess_product_url(url)
            == "https://frinjcoffee.com/products/soaring-hill-grove-traditional-washed-geisha"
        )

    def test_plain_product_url_unchanged(self, scraper):
        url = "https://frinjcoffee.com/products/california-dark-roast"
        assert scraper.preprocess_product_url(url) == url


class TestExtractProductUrls:
    def _stub_products(self, scraper, products):
        async def fake_fetch(products_json_url):
            return products

        scraper._fetch_all_shopify_products = fake_fetch

    @pytest.mark.asyncio
    async def test_extracts_canonical_urls_with_metadata(self, scraper):
        self._stub_products(scraper, _fixture_products())

        urls = await scraper._extract_product_urls_from_store(STORE_URL)

        assert all(u.startswith("https://frinjcoffee.com/products/") for u in urls)
        assert not any("/collections/" in u for u in urls)
        assert "https://frinjcoffee.com/products/california-dark-roast" in urls
        assert (
            "https://frinjcoffee.com/products/soaring-hill-grove-traditional-washed-geisha" in urls
        )
        # Product data + stock status keyed by the canonical URL
        assert set(scraper._shopify_product_data) == set(urls)
        assert set(scraper._shopify_stock_status) == set(urls)

    @pytest.mark.asyncio
    async def test_subscription_and_steeped_bags_excluded(self, scraper):
        self._stub_products(scraper, _fixture_products())

        urls = await scraper._extract_product_urls_from_store(STORE_URL)

        # VARIETAL OF THE MONTH SUBSCRIPTION and the single-serve steeped bags
        # are excluded by handle substring, never hardcoded bean values.
        assert "https://frinjcoffee.com/products/varietal-of-the-month" not in urls
        assert "https://frinjcoffee.com/products/single-serve-instant-frinj-coffee-packets" not in urls

    @pytest.mark.asyncio
    async def test_stock_status_reflects_variant_availability(self, scraper):
        self._stub_products(scraper, _fixture_products())

        urls = await scraper._extract_product_urls_from_store(STORE_URL)
        for url in urls:
            assert scraper._shopify_stock_status[url] is True

    @pytest.mark.asyncio
    async def test_out_of_stock_variant_tracked(self, scraper):
        products = _fixture_products()
        products[0]["variants"][0]["available"] = False
        self._stub_products(scraper, products)

        await scraper._extract_product_urls_from_store(STORE_URL)
        assert scraper._shopify_stock_status[f"https://frinjcoffee.com/products/{products[0]['handle']}"] is False


class TestPreprocessProductSoup:
    PAGE_HTML = """
    <html><head><title>Frinj</title></head><body>
      <div id="shopify-section-header">nav chrome</div>
      <div class="product--root"><h1>SOARING HILL GROVE</h1></div>
      <div id="shopify-section-x__collapsible_rows_abc">
        <div class="collapsible-rows--root">
          <div class="collapsible-rows--main">
            <div class="collapsible-rows--left">
              <div class="collapsible-rows--block">
                <collapsible-row-element class="collapsible-row--root">
                  <button class="collapsible-row--toggle" aria-expanded="true">
                    <label class="collapsible-row--heading">Coffee Varietal</label>
                  </button>
                  <div class="collapsible-row--wrapper">
                    <div class="collapsible-row--content"><p>Geisha</p></div>
                  </div>
                </collapsible-row-element>
              </div>
            </div>
            <div class="collapsible-rows--right">
              <div class="collapsible-rows--block">
                <collapsible-row-element class="collapsible-row--root">
                  <button class="collapsible-row--toggle" aria-expanded="true">
                    <label class="collapsible-row--heading">Tasting Notes</label>
                  </button>
                  <div class="collapsible-row--wrapper">
                    <div class="collapsible-row--content">
                      <ul><li>Apple</li><li>Chrysanthemum</li><li>Milk Chocolate</li></ul>
                    </div>
                  </div>
                </collapsible-row-element>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div id="shopify-section-footer">footer chrome</div>
    </body></html>
    """

    def _pruned_text(self, scraper):
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(self.PAGE_HTML, "html.parser")
        pruned = scraper.preprocess_product_soup(soup)
        assert pruned.body is not None  # minimal soup keeps a body for JSON injection
        return pruned.get_text(separator=" ", strip=True)

    def test_keeps_accordion_content(self, scraper):
        text = self._pruned_text(scraper)
        assert "Geisha" in text
        assert "Tasting Notes" in text
        assert "Apple" in text
        assert "Chrysanthemum" in text

    def test_drops_page_chrome(self, scraper):
        text = self._pruned_text(scraper)
        assert "nav chrome" not in text
        assert "footer chrome" not in text

    def test_unrelated_page_returned_unchanged(self, scraper):
        from bs4 import BeautifulSoup

        soup = BeautifulSoup("<html><body><p>no accordions here</p></body></html>", "html.parser")
        pruned = scraper.preprocess_product_soup(soup)
        assert pruned is soup


class TestPostprocessCurrency:
    def test_pins_usd_currency(self, scraper):
        from kissaten.schemas import CoffeeBean

        bean = CoffeeBean(
            name="Test Bean",
            url="https://frinjcoffee.com/products/test-bean",
            roaster="Frinj",
            origins=[],
            price_options=[],
            currency="GBP",  # wrong on purpose; postprocess must overwrite
        )
        out = scraper.postprocess_extracted_bean(bean)
        assert out is not None
        assert out.currency == "USD"
