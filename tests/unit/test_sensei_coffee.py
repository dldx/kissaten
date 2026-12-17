"""Unit tests for the Sensei Coffee scraper (fixture-based, no network)."""

import json
from pathlib import Path

import pytest

from kissaten.scrapers.registry import get_registry
from kissaten.scrapers.sensei_coffee import SenseiCoffeeScraper

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "sensei_coffee_products.json"
PRODUCTS_JSON_URL = "https://sensei.coffee/collections/coffee-beans/products.json"


def _fixture_products() -> list[dict]:
    return json.loads(FIXTURE.read_text())["products"]


@pytest.fixture
def scraper():
    return SenseiCoffeeScraper()


def test_registry_entry():
    info = get_registry().get_scraper_info("sensei-coffee")
    assert info is not None
    assert info.roaster_name == "Sensei Coffee"
    assert info.display_name == "Sensei Coffee"
    assert info.currency == "DKK"
    assert info.country == "Denmark"
    assert info.website == "https://sensei.coffee"
    assert info.requires_api_key is True
    assert info.status == "available"


def test_roaster_name_matches_registry(scraper):
    assert scraper.roaster_name == "Sensei Coffee"


def test_home_currency_is_pinned(scraper):
    # Shopify Markets geolocation can present converted prices (EUR observed
    # from a non-DK IP); products.json reports DKK at rate 1.0, so the home
    # currency must be pinned and never overridden by detection.
    assert scraper.store_currency == "DKK"
    assert scraper._currency_detected is True


def test_json_only_mode(scraper):
    # The products.json body_html carries the full spec sheet (origin,
    # process, varieties, altitude, tasting notes), so no page scraping.
    assert scraper.scrape_product_pages is False
    assert scraper.cache_product_pages is False


@pytest.mark.asyncio
async def test_extracts_canonical_product_urls(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    # The storefront links products as /products/<handle> (no collection segment).
    assert all(u.startswith("https://sensei.coffee/products/") for u in urls)
    assert "https://sensei.coffee/products/gitega-hills" in urls
    assert "https://sensei.coffee/products/maya" in urls
    assert "https://sensei.coffee/products/dhilgee-wete" in urls


@pytest.mark.asyncio
async def test_all_fixture_products_are_coffee(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    # The curated collection carries 18 coffee products; all should survive.
    assert len(urls) == 18


@pytest.mark.asyncio
async def test_subscriptions_and_membership_are_excluded(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    assert not any("subscription" in u for u in urls)
    assert not any("membership" in u for u in urls)


@pytest.mark.asyncio
async def test_non_coffee_products_from_all_collection_are_excluded(scraper, mocker):
    products = _fixture_products()
    # Simulate products that only exist in /collections/all.
    products.append(
        {
            "handle": "essential-coffee-subscription",
            "title": "Essential Coffee Subscription",
            "product_type": "Subscription",
            "variants": [{"available": True, "price": "250.00"}],
        }
    )
    products.append(
        {
            "handle": "sensei-membership",
            "title": "Sensei Membership",
            "product_type": None,
            "variants": [{"available": True, "price": "50.00"}],
        }
    )
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=products)

    urls = await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    assert not any("subscription" in u for u in urls)
    assert not any("membership" in u for u in urls)


@pytest.mark.asyncio
async def test_stock_status_keyed_by_canonical_url(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    url = "https://sensei.coffee/products/gitega-hills"
    assert url in scraper._shopify_stock_status
    assert scraper._shopify_stock_status[url] is True
    assert url in scraper._shopify_product_data
    assert scraper._shopify_product_data[url]["title"] == "Rwanda Gitega Hills"


@pytest.mark.asyncio
async def test_sold_out_product_tracked_as_out_of_stock(scraper, mocker):
    mocker.patch.object(scraper, "_fetch_all_shopify_products", return_value=_fixture_products())

    await scraper._extract_product_urls_from_store(PRODUCTS_JSON_URL)

    # el-filo-2 (San Sebastian) has every variant unavailable in the fixture.
    assert scraper._shopify_stock_status["https://sensei.coffee/products/el-filo-2"] is False


@pytest.mark.asyncio
async def test_preprocess_product_url_always_canonicalizes(scraper):
    assert (
        scraper.preprocess_product_url("https://sensei.coffee/collections/coffee-beans/products/maya")
        == "https://sensei.coffee/products/maya"
    )
    assert scraper.preprocess_product_url("https://sensei.coffee/products/maya") == "https://sensei.coffee/products/maya"
