"""Unit tests for the bounded LRU + TTL async cache decorator."""

import inspect

import pytest

from kissaten.api.cache_utils import bounded_cached


@pytest.mark.asyncio
async def test_bounded_cached_evicts_lru_entries():
    calls = 0

    @bounded_cached(maxsize=2, ttl=60)
    async def fetch(key: str) -> str:
        nonlocal calls
        calls += 1
        return f"val:{key}:{calls}"

    assert await fetch("a") == "val:a:1"
    assert await fetch("b") == "val:b:2"
    # Touch "a" so "b" becomes least recently used.
    assert await fetch("a") == "val:a:1"
    # Adding "c" must evict "b", keeping cache size capped at 2.
    assert await fetch("c") == "val:c:3"
    assert fetch.cache_info().currsize == 2
    assert fetch.cache_info().hits == 1
    assert fetch.cache_info().misses == 3

    # "a" is still cached, "b" must recompute.
    assert await fetch("a") == "val:a:1"
    assert await fetch("b") == "val:b:4"
    assert fetch.cache_info().currsize == 2


@pytest.mark.asyncio
async def test_bounded_cached_expires_after_ttl(monkeypatch):
    now = 100.0
    monkeypatch.setattr("kissaten.api.cache_utils.time.monotonic", lambda: now)

    calls = 0

    @bounded_cached(maxsize=4, ttl=10.0)
    async def fetch(x: int) -> int:
        nonlocal calls
        calls += 1
        return x * 10 + calls

    assert await fetch(1) == 11
    now = 105.0
    assert await fetch(1) == 11  # hit before expiry
    now = 111.0
    assert await fetch(1) == 12  # recomputed after expiry


def test_bounded_cached_preserves_signature():
    @bounded_cached(maxsize=4, ttl=60)
    async def endpoint(slug: str, limit: int = 10) -> dict:
        return {"slug": slug, "limit": limit}

    sig = inspect.signature(endpoint)
    assert list(sig.parameters.keys()) == ["slug", "limit"]
    assert sig.parameters["limit"].default == 10
