"""Tests for PriceCache."""
import asyncio
from datetime import datetime, timezone
import pytest
from app.market_data.cache import PriceCache
from app.market_data.interface import PriceUpdate


def _make_update(ticker: str, price: float) -> PriceUpdate:
    return PriceUpdate(ticker=ticker, price=price, previous_price=price - 1, timestamp=datetime.now(timezone.utc))


@pytest.mark.asyncio
async def test_cache_update_and_get():
    cache = PriceCache()
    update = _make_update("AAPL", 190.0)
    await cache.update(update)
    result = cache.get("AAPL")
    assert result is not None
    assert result.price == 190.0


@pytest.mark.asyncio
async def test_cache_get_missing_returns_none():
    cache = PriceCache()
    assert cache.get("UNKNOWN") is None


@pytest.mark.asyncio
async def test_cache_get_all():
    cache = PriceCache()
    await cache.update(_make_update("AAPL", 190.0))
    await cache.update(_make_update("MSFT", 415.0))
    all_prices = cache.get_all()
    assert set(all_prices.keys()) == {"AAPL", "MSFT"}


@pytest.mark.asyncio
async def test_cache_subscriber_receives_updates():
    cache = PriceCache()
    queue = cache.subscribe()
    update = _make_update("TSLA", 175.0)
    await cache.update(update)
    received = await asyncio.wait_for(queue.get(), timeout=1.0)
    assert received.ticker == "TSLA"
    assert received.price == 175.0


@pytest.mark.asyncio
async def test_cache_unsubscribe():
    cache = PriceCache()
    queue = cache.subscribe()
    cache.unsubscribe(queue)
    # After unsubscribing, no errors and queue stays empty
    await cache.update(_make_update("AAPL", 190.0))
    assert queue.empty()


@pytest.mark.asyncio
async def test_cache_clear():
    cache = PriceCache()
    await cache.update(_make_update("AAPL", 190.0))
    cache.clear()
    assert cache.get("AAPL") is None
    assert cache.get_all() == {}


@pytest.mark.asyncio
async def test_cache_multiple_subscribers():
    cache = PriceCache()
    q1 = cache.subscribe()
    q2 = cache.subscribe()
    await cache.update(_make_update("NVDA", 875.0))
    r1 = await asyncio.wait_for(q1.get(), timeout=1.0)
    r2 = await asyncio.wait_for(q2.get(), timeout=1.0)
    assert r1.ticker == "NVDA"
    assert r2.ticker == "NVDA"
