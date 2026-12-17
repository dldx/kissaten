"""Unit tests for the Loquat Coffee scraper (fixture-based, no network).

Loquat runs a Vue SPA on Square Online whose public store API
(``cdn5.editmysite.com``) supplies the catalogue, per-product detail and SKUs.
"""

import json
from pathlib import Path

from kissaten.schemas import CoffeeBean
from kissaten.scrapers.loquat import (
    STORE_API_BASE,
    LoquatScraper,
    _parse_weight_grams,
)
from kissaten.scrapers.registry import get_registry

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _make_scraper() -> LoquatScraper:
    return LoquatScraper(api_key="test-api-key")


def test_registry_entry():
    info = get_registry().get_scraper_info("loquat")
    assert info is not None
    assert info.display_name == "Loquat"
    assert info.roaster_name == "Loquat"
    assert info.currency == "USD"
    assert info.country == "United States"
    assert info.requires_api_key is True
    assert info.status == "available"


def test_roaster_name_matches_registry():
    assert _make_scraper().roaster_name == "Loquat"


async def test_store_urls_target_coffee_categories_only():
    scraper = _make_scraper()
    urls = await scraper.get_store_urls()
    # Parent COFFEE category + its ESSENTIAL/PRESTIGE/SUPERIOR/VANTAGE/NANO
    # subcategories. Merch categories (WARDROBE, EQUIPMENT, LIMITED, events)
    # are never queried.
    assert len(urls) == 6
    assert all(url.startswith(f"{STORE_API_BASE}/products?") for url in urls)
    assert all("categories[]=" in url for url in urls)
    # Merch category IDs must not appear in any listing URL.
    merch_ids = {"J25DUOQA45ZREYZ2CYIXNP74", "QMFI7CG5DI5GNMG3VFAVJCXE", "WNUKDKQEMXQ6EX2VLMF2463M"}
    assert not any(mid in url for url in urls for mid in merch_ids)


async def test_extracts_only_visible_in_stock_urls(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch_json(url: str):
        return _load("loquat_products.json")

    monkeypatch.setattr(scraper, "_fetch_json", fake_fetch_json)
    urls = await scraper._extract_product_urls_from_store(
        f"{STORE_API_BASE}/products?page=1&per_page=50&categories[]=E2NAAAIQSSCHVFYWD4T727FT"
    )

    assert (
        "https://www.loquatcoffee.com/product/esmeralda-higo-9fb-special-geisha-washed/O5GEBELAGREXGBRW3CS4H72L" in urls
    )
    assert "https://www.loquatcoffee.com/product/quat-everyday-espresso-blend/PACBMXSQLHM5UVWNME5XMPLD" in urls
    # Sold-out product (storefront shows the "Out of stock" badge) is excluded.
    assert "https://www.loquatcoffee.com/product/costa-rica-herbaz-villa-sarchi-semi-washed/808" not in urls
    # Hidden product is excluded.
    assert "https://www.loquatcoffee.com/product/night-drive-decaf/5X2JYY5ZEOZI7467TOG7WVCT" not in urls


async def test_failed_api_fetch_returns_empty(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch_json(url: str):
        return None

    monkeypatch.setattr(scraper, "_fetch_json", fake_fetch_json)
    assert (
        await scraper._extract_product_urls_from_store(
            f"{STORE_API_BASE}/products?page=1&per_page=50&categories[]=E2NAAAIQSSCHVFYWD4T727FT"
        )
        == []
    )


def test_weight_parsing():
    assert _parse_weight_grams("250g") == 250
    assert _parse_weight_grams("2lb") == 907
    assert _parse_weight_grams("1/2 lb bag") == 227
    assert _parse_weight_grams("12 oz") == 340
    assert _parse_weight_grams("1 kg") == 1000
    assert _parse_weight_grams("Default") is None
    # Out-of-schema weights are rejected rather than emitted.
    assert _parse_weight_grams("2 g") is None


async def test_build_product_summary_html(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch_json(url: str):
        if "/skus" in url:
            return _load("loquat_skus.json")
        return _load("loquat_detail.json")

    monkeypatch.setattr(scraper, "_fetch_json", fake_fetch_json)
    html = await scraper._fetch_product_summary_html(
        "https://www.loquatcoffee.com/product/quat-everyday-espresso-blend/PACBMXSQLHM5UVWNME5XMPLD"
    )

    assert html is not None
    assert "QUAT Everyday Espresso Blend" in html
    # The structured description lines survive into the summary.
    assert "Flavor Notes: chocolate ganache, hazelnut praline, creamy" in html
    # Per-size SKU variants are rendered with parsed weights.
    assert "250g (250 g) | Price: $20.00 USD" in html
    assert "2lb (907 g) | Price: $50.00 USD" in html


async def test_fetch_page_serves_product_pages_from_api(monkeypatch):
    scraper = _make_scraper()

    async def fake_fetch_json(url: str):
        if "/skus" in url:
            return _load("loquat_skus.json")
        return _load("loquat_detail.json")

    monkeypatch.setattr(scraper, "_fetch_json", fake_fetch_json)
    soup = await scraper.fetch_page(
        "https://www.loquatcoffee.com/product/quat-everyday-espresso-blend/PACBMXSQLHM5UVWNME5XMPLD"
    )
    assert soup is not None
    assert "QUAT Everyday Espresso Blend" in soup.get_text(" ", strip=True)


def test_currency_pinned_in_postprocess():
    scraper = _make_scraper()
    bean = CoffeeBean(
        name="Test Bean",
        url="https://www.loquatcoffee.com/product/test-bean/ABC123",
        roaster="Loquat",
        origins=[],
        price_options=[],
        currency="GBP",
    )
    assert scraper.postprocess_extracted_bean(bean).currency == "USD"
