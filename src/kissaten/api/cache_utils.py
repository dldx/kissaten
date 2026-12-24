"""Bounded in-memory LRU + TTL cache decorator for async API endpoints.

``aiocache.SimpleMemoryCache`` has no ``maxsize`` eviction; decorating
high-cardinality endpoints (``/v1/search``, ``/v1/origins/.../farm``,
``/v1/tasting-note-categories``) with an unbounded cache allows crawlers to
grow the Python heap into gigabytes of swap. This helper caps every cached
endpoint to a fixed entry count and optional TTL using ``OrderedDict``.
"""

from __future__ import annotations

import functools
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple, ParamSpec, TypeVar

P = ParamSpec("P")
R = TypeVar("R")


class CacheInfo(NamedTuple):
    hits: int
    misses: int
    maxsize: int
    currsize: int


def _make_cache_key(func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    ordered_kwargs = sorted(kwargs.items())
    return f"{func.__module__ or ''}.{func.__qualname__}:{args!r}:{ordered_kwargs!r}"


def bounded_cached(
    maxsize: int = 128,
    ttl: float | None = 3600.0,
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Async LRU + TTL cache decorator with a hard upper bound on entries.

    Preserves the wrapped function's signature via ``functools.wraps`` so
    FastAPI parameter inspection (``Query``, ``Annotated``, etc.) continues
    to work identically.
    """
    if maxsize < 1:
        raise ValueError("maxsize must be >= 1")

    def decorator(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        hits = 0
        misses = 0

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            nonlocal hits, misses
            key = _make_cache_key(func, args, kwargs)
            now = time.monotonic()

            entry = store.get(key)
            if entry is not None:
                expires_at, value = entry
                if now < expires_at:
                    store.move_to_end(key)
                    hits += 1
                    return value
                del store[key]

            misses += 1
            value = await func(*args, **kwargs)

            # Evict expired entries opportunistically before enforcing maxsize.
            if ttl is not None and len(store) >= maxsize:
                expired_keys = [k for k, (exp, _) in store.items() if now >= exp]
                for k in expired_keys:
                    del store[k]

            while len(store) >= maxsize:
                store.popitem(last=False)

            expires_at = now + ttl if ttl is not None else math.inf
            store[key] = (expires_at, value)
            return value

        def cache_clear() -> None:
            nonlocal hits, misses
            store.clear()
            hits = 0
            misses = 0

        def cache_info() -> CacheInfo:
            return CacheInfo(hits=hits, misses=misses, maxsize=maxsize, currsize=len(store))

        wrapper.cache_clear = cache_clear  # type: ignore[attr-defined]
        wrapper.cache_info = cache_info  # type: ignore[attr-defined]
        return wrapper

    return decorator
