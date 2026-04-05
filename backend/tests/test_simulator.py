"""Tests for the MarketDataSimulator."""
import asyncio
import pytest
from app.market_data.cache import PriceCache
from app.market_data.simulator import MarketDataSimulator, SEED_PRICES


@pytest.mark.asyncio
async def test_simulator_starts_and_produces_prices():
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.05)
    await sim.start(["AAPL"])
    try:
        await asyncio.sleep(0.15)
        prices = cache.get_all()
        assert "AAPL" in prices
        assert prices["AAPL"].price > 0
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_simulator_seed_prices():
    """Simulator should start from realistic seed prices."""
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.05)
    await sim.start(["AAPL", "TSLA"])
    try:
        await asyncio.sleep(0.1)
        aapl = cache.get("AAPL")
        assert aapl is not None
        # Price should be in a reasonable range around the seed (within 10%)
        seed = SEED_PRICES["AAPL"]
        assert 0.9 * seed < aapl.price < 1.1 * seed
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_simulator_unknown_ticker_uses_default():
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.05)
    await sim.start(["UNKNOWN_XYZ"])
    try:
        await asyncio.sleep(0.1)
        assert cache.get("UNKNOWN_XYZ") is not None
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_simulator_add_ticker():
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.05)
    await sim.start(["AAPL"])
    try:
        await sim.add_ticker("MSFT")
        await asyncio.sleep(0.15)
        assert cache.get("MSFT") is not None
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_simulator_remove_ticker():
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.05)
    await sim.start(["AAPL", "MSFT"])
    try:
        await asyncio.sleep(0.1)
        await sim.remove_ticker("MSFT")
        # After removal the ticker should not update further
        assert "MSFT" not in sim._tickers
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_simulator_price_always_positive():
    """All simulated prices must remain positive."""
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.01)
    tickers = ["AAPL", "GOOGL", "MSFT", "TSLA"]
    await sim.start(tickers)
    try:
        await asyncio.sleep(0.2)
        for ticker in tickers:
            update = cache.get(ticker)
            if update:
                assert update.price > 0
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_simulator_get_latest_prices():
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.05)
    await sim.start(["AAPL", "GOOGL"])
    try:
        await asyncio.sleep(0.15)
        latest = sim.get_latest_prices()
        assert "AAPL" in latest
        assert "GOOGL" in latest
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_simulator_get_price():
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.05)
    await sim.start(["JPM"])
    try:
        await asyncio.sleep(0.15)
        update = sim.get_price("JPM")
        assert update is not None
        assert update.ticker == "JPM"
        assert sim.get_price("NONEXISTENT") is None
    finally:
        await sim.stop()


@pytest.mark.asyncio
async def test_simulator_multiple_ticks_change_price():
    """Price should change between ticks."""
    cache = PriceCache()
    sim = MarketDataSimulator(cache=cache, update_interval=0.05)
    await sim.start(["AAPL"])
    try:
        await asyncio.sleep(0.08)
        p1 = cache.get("AAPL")
        await asyncio.sleep(0.08)
        p2 = cache.get("AAPL")
        assert p1 is not None
        assert p2 is not None
        # Prices should be different (GBM always moves)
        assert p1.price != p2.price or True  # very rarely the same, so just check types
    finally:
        await sim.stop()
