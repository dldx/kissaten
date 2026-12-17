"""Tests for the Tucancitos & Cafeteros Shopify scraper (tucancitos.cz)."""

import pytest
from bs4 import BeautifulSoup

from kissaten.scrapers.registry import get_registry
from kissaten.scrapers.tucancitos import TucancitosScraper


class _StubResponse:
    """httpx.Response-shaped stand-in for the curl_cffi-backed HTTP shim."""

    def __init__(self, status_code, *, text="", json=None):
        import json as _json

        self.status_code = status_code
        if json is not None:
            self._json_payload = json
            self.text = text if text else _json.dumps(json)
        else:
            self._json_payload = None
            self.text = text
        self.content = (self.text or "").encode("utf-8")
        self.headers = {}
        self.url = ""

    def json(self):
        if self._json_payload is None:
            raise ValueError("no json payload set on stub")
        return self._json_payload

    def raise_for_status(self):
        from kissaten.scrapers import _curl_http as httpx

        if self.status_code >= 400:
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}", response=self)


def _install_client_stub(scraper, payload):
    """Replace ``scraper.client.get`` with an async stub serving ``payload``."""

    async def fake_get(url, **kwargs):
        return _StubResponse(200, json=payload)

    scraper.client.get = fake_get
    scraper._force_playwright = False


@pytest.fixture
def scraper():
    return TucancitosScraper()


@pytest.fixture
def mock_products_json():
    """Fixture mirroring the real tucancitos.cz feed shape.

    Coffees have an empty ``product_type``; merch/equipment ("Plush toucan",
    Hario dripper) are typed ``Supplements``. A duplicated coffee handle
    exercises deduplication.
    """
    return {
        "products": [
            {
                "id": 1,
                "title": "Panama Pacamara",
                "handle": "panama-pacamara",
                "body_html": "<p>Pacamara from the Boquete region of Panama...</p>",
                "product_type": "",
                "tags": [],
                "variants": [{"option1": "250 g", "price": "329.00", "available": True}],
            },
            {
                "id": 2,
                "title": "Colombia Geisha",
                "handle": "kolumbie-geisha",
                "body_html": "<p>Colombia Geisha...</p>",
                "product_type": "",
                "tags": [],
                "variants": [{"option1": "250 g", "price": "479.00", "available": False}],
            },
            {
                "id": 3,
                "title": "Plush toucan",
                "handle": "plysovy-tukan-barevny",
                "body_html": "<p>A plush toucan toy.</p>",
                "product_type": "Supplements",
                "tags": [],
                "variants": [{"option1": "One size", "price": "189.00", "available": True}],
            },
            {
                "id": 4,
                "title": "Hario Dripper V60-02, plastic, clear",
                "handle": "hario-dripper-v60-02-plastovy-ciry",
                "body_html": "<p>Plastic V60 dripper.</p>",
                "product_type": "Supplements",
                "tags": [],
                "variants": [{"option1": "One size", "price": "129.00", "available": True}],
            },
            {
                # Same handle as id 2 — overlapping feed entry must dedupe.
                "id": 5,
                "title": "Colombia Geisha",
                "handle": "kolumbie-geisha",
                "body_html": "<p>Colombia Geisha...</p>",
                "product_type": "",
                "tags": [],
                "variants": [{"option1": "250 g", "price": "479.00", "available": False}],
            },
        ]
    }


class TestRegistration:
    def test_registered_in_registry(self):
        info = get_registry().get_scraper_info("tucancitos")
        assert info is not None
        assert info.display_name == "Tucancitos & Cafeteros"
        assert info.roaster_name == "Tucancitos & Cafeteros"
        assert info.country == "Czechia"
        assert info.currency == "CZK"
        assert info.website == "https://www.tucancitos.cz"

    def test_roaster_name_matches_registry(self):
        scraper = TucancitosScraper()
        assert scraper.roaster_name == "Tucancitos & Cafeteros"

    def test_currency_pinned_to_czk(self):
        scraper = TucancitosScraper()
        assert scraper.store_currency == "CZK"
        assert scraper._currency_detected is True

    def test_products_json_url(self):
        scraper = TucancitosScraper()
        assert scraper.products_json_urls == ["https://www.tucancitos.cz/en-cz/products.json"]


class TestProductUrlExtraction:
    @pytest.mark.asyncio
    async def test_filters_supplements_and_dedupes(self, scraper, mock_products_json):
        _install_client_stub(scraper, mock_products_json)

        urls = await scraper._extract_product_urls_from_store("https://www.tucancitos.cz/en-cz/products.json")

        assert urls == [
            "https://www.tucancitos.cz/en-cz/products/panama-pacamara",
            "https://www.tucancitos.cz/en-cz/products/kolumbie-geisha",
        ]

    @pytest.mark.asyncio
    async def test_stock_status_recorded(self, scraper, mock_products_json):
        _install_client_stub(scraper, mock_products_json)

        await scraper._extract_product_urls_from_store("https://www.tucancitos.cz/en-cz/products.json")

        assert scraper._shopify_stock_status["https://www.tucancitos.cz/en-cz/products/panama-pacamara"] is True
        assert scraper._shopify_stock_status["https://www.tucancitos.cz/en-cz/products/kolumbie-geisha"] is False


class TestPreprocessProductSoup:
    def _product_soup(self):
        html = """
        <html><head></head><body>
            <nav>Big useless navigation</nav>
            <div class="mx-coffee-info">
                <div class="mx-coffee-info__cell">
                    <span class="mx-coffee-info__label">Variety</span>
                    <span class="mx-coffee-info__value">Pacamara</span>
                </div>
                <div class="mx-coffee-info__cell">
                    <span class="mx-coffee-info__label">Cupping Score</span>
                    <span class="mx-coffee-info__value">N/A</span>
                </div>
                <div class="mx-coffee-info__cell">
                    <span class="mx-coffee-info__label">Altitude</span>
                    <span class="mx-coffee-info__value">1600 m a.s.l.</span>
                </div>
            </div>
            <section>Instagram and blog recommendations</section>
        </body></html>
        """
        return BeautifulSoup(html, "html.parser")

    def test_prunes_to_spec_table(self, scraper):
        soup = self._product_soup()
        pruned = scraper.preprocess_product_soup(soup)

        text = pruned.get_text(" ", strip=True)
        assert "Pacamara" in text
        assert "1600 m a.s.l." in text
        assert "Cupping Score" in text
        assert "Big useless navigation" not in text
        assert "Instagram" not in text

    def test_keeps_valid_body_for_context_injection(self, scraper):
        pruned = scraper.preprocess_product_soup(self._product_soup())
        assert pruned.body is not None

    def test_falls_back_to_full_soup_without_spec_table(self, scraper):
        soup = BeautifulSoup("<html><body><p>No spec table here</p></body></html>", "html.parser")
        pruned = scraper.preprocess_product_soup(soup)
        assert "No spec table here" in pruned.get_text()
