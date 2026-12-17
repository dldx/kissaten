"""Unit tests for the Moonway Coffee Roaster scraper (fixture-based, no network).

The fixture mirrors the live ``products.json`` (29 products, including the
merch, session-service, drip-bag-customization and coffee-liqueur items that
must be filtered out).

Covered per-scraper behaviour:
- HKD currency pinned with ``_currency_detected=True`` (Shopify Markets
  geo-converts datacenter requests without the country=HK param).
- country=HK appended to every listing request.
- Product URLs canonicalized to ``/products/<handle>``.
- Non-coffee products (merch, sessions, drip-bag customization, coffee
  liqueur) are excluded by slug or by title.
"""

import json
from pathlib import Path

from kissaten.scrapers.moonway_coffee_roaster import MoonwayCoffeeRoasterScraper
from kissaten.scrapers.registry import get_registry

FIXTURES = Path(__file__).parent.parent / "fixtures"

PRODUCTS_JSON_URL = "https://moonwayroaster.coffee/products.json"


def _fixture_products() -> list[dict]:
    return json.loads((FIXTURES / "moonway_coffee_roaster_products.json").read_text())["products"]


def _make_scraper() -> MoonwayCoffeeRoasterScraper:
    return MoonwayCoffeeRoasterScraper()


def test_registry_entry():
    info = get_registry().get_scraper_info("moonway-coffee-roaster")
    assert info is not None
    assert info.roaster_name == "Moonway Coffee Roaster"
    assert info.display_name == "Moonway Coffee Roaster"
    assert info.currency == "HKD"
    assert info.country == "Hong Kong"
    assert info.requires_api_key is True
    assert info.status == "available"


def test_roaster_name_matches_registry():
    scraper = _make_scraper()
    info = get_registry().get_scraper_info("moonway-coffee-roaster")
    assert scraper.roaster_name == info.roaster_name


async def test_store_urls():
    scraper = _make_scraper()
    assert await scraper.get_store_urls() == [PRODUCTS_JSON_URL]


async def test_extracts_only_coffee_products(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch(url):
        return _fixture_products()

    monkeypatch.setattr(scraper, "_fetch_all_shopify_products", fake_fetch)
    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    # 29 products in the feed; 5 non-bean items must be dropped.
    assert len(urls) == 24

    included = {u.rsplit("/", 1)[-1] for u in urls}
    # Merch, service, drip-bag customization and liqueur items are excluded.
    assert "moon-way-cup-pre-order-mid-october-ready" not in included
    assert "moon-way-2-tone-bag" not in included
    assert "1-on-1-2-service-brewing-cupping" not in included
    # Drip bag customization hides behind a coffee-looking handle; the title
    # filter must catch it.
    assert "kenya-nyrie-gaikundo-sl28-sl34-ruiru-11-natural" not in included
    assert "moonlight-orchard" not in included

    # Real beans survive.
    assert "costa-rica-volcan-azul-geisha-red-honey" in included
    assert "brazil-minas-cerrado-san-coffee-blend-natural-filter-and-espresso" in included
    assert "kenya-kiambu-gititu-factory-aa" in included


async def test_hkd_pinned_and_detected():
    scraper = _make_scraper()
    assert scraper.store_currency == "HKD"
    assert scraper._currency_detected is True


def test_postprocess_forces_hkd():
    from kissaten.schemas import CoffeeBean

    scraper = _make_scraper()
    bean = CoffeeBean(
        name="Costa Rica Volcán Azul Geisha",
        roaster="Moonway Coffee Roaster",
        url="https://moonwayroaster.coffee/products/costa-rica-volcan-azul-geisha-red-honey",
        origins=[],
        price_options=[],
        currency="USD",
    )
    out = scraper.postprocess_extracted_bean(bean)
    assert out is not None
    assert out.currency == "HKD"


async def test_listing_requests_pin_hk_market(mocker):
    scraper = _make_scraper()
    recorded_urls = []

    async def fake_escalation(url: str):
        recorded_urls.append(url)
        return {"products": []}, False

    mocker.patch.object(scraper, "_fetch_page_with_escalation", side_effect=fake_escalation)

    await scraper._fetch_all_shopify_products(PRODUCTS_JSON_URL)

    assert recorded_urls == [f"{PRODUCTS_JSON_URL}?country=HK&limit=250&page=1"]


async def test_canonicalizes_to_no_collection_urls(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch(url):
        return [_fixture_products()[0]]

    monkeypatch.setattr(scraper, "_fetch_all_shopify_products", fake_fetch)
    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    assert urls == ["https://moonwayroaster.coffee/products/costa-rica-volcan-azul-geisha-red-honey"]


def test_title_filter_rejects_non_bean_titles():
    scraper = _make_scraper()
    assert scraper.is_coffee_product_name("Drip bag customization(DM for detail)") is False
    assert scraper.is_coffee_product_name("1 on 1/ multiplayer  service - Brewing/Cupping （DM For detail)") is False
    assert scraper.is_coffee_product_name("Moonway 2 tone bag") is True  # slug filter handles merch
    assert scraper.is_coffee_product_name("Ethiopia Sidama Alo Village Pearl Washed 74158") is True
