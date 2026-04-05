"""Market data simulator using Geometric Brownian Motion (GBM)."""
import asyncio
import math
import random
from datetime import datetime, timezone
from typing import Optional

from .interface import MarketDataProvider, PriceUpdate
from .cache import PriceCache

# Realistic seed prices for default tickers
SEED_PRICES: dict[str, float] = {
    "AAPL": 190.50,
    "GOOGL": 175.30,
    "MSFT": 415.20,
    "AMZN": 182.60,
    "TSLA": 175.80,
    "NVDA": 875.40,
    "META": 490.10,
    "JPM": 195.30,
    "V": 275.60,
    "NFLX": 645.20,
}

DEFAULT_PRICE = 100.0

# GBM parameters (annualized)
ANNUAL_DRIFT = 0.08          # 8% annual drift
ANNUAL_VOLATILITY = 0.25     # 25% annual volatility
UPDATE_INTERVAL = 0.5        # seconds between updates

# Correlation groups — tickers in the same group have correlated moves
CORRELATION_GROUPS: list[list[str]] = [
    ["AAPL", "MSFT", "GOOGL", "META", "NVDA"],   # Big Tech
    ["TSLA", "NVDA"],                              # Growth/momentum
    ["JPM", "V"],                                  # Financials
    ["AMZN", "NFLX"],                              # Consumer internet
]

# Event parameters
EVENT_PROBABILITY = 0.002    # Per-tick probability of a spike event
EVENT_MIN_MOVE = 0.02        # 2% minimum spike
EVENT_MAX_MOVE = 0.05        # 5% maximum spike


def _get_correlation_factor(ticker: str, shared_noise: float) -> float:
    """Return a blended noise value incorporating market-wide correlation."""
    for group in CORRELATION_GROUPS:
        if ticker in group:
            # 40% shared noise, 60% idiosyncratic
            return 0.4 * shared_noise + 0.6 * random.gauss(0, 1)
    return random.gauss(0, 1)


class MarketDataSimulator(MarketDataProvider):
    """
    Simulates live market data using Geometric Brownian Motion.

    Each tick advances prices by a GBM step. Occasional random "events"
    produce dramatic 2-5% moves on individual tickers for visual drama.
    """

    def __init__(self, cache: PriceCache, update_interval: float = UPDATE_INTERVAL) -> None:
        self._cache = cache
        self._update_interval = update_interval
        self._tickers: set[str] = set()
        self._prices: dict[str, float] = {}
        self._task: Optional[asyncio.Task] = None
        self._running = False

        # Pre-compute dt for GBM
        self._dt = update_interval / (252 * 6.5 * 3600)  # fraction of trading year

    async def start(self, tickers: list[str]) -> None:
        """Start simulating prices for the given tickers."""
        for ticker in tickers:
            self._tickers.add(ticker)
            self._prices[ticker] = SEED_PRICES.get(ticker, DEFAULT_PRICE)

        self._running = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop the simulation."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def add_ticker(self, ticker: str) -> None:
        """Add a ticker to the simulation."""
        if ticker not in self._tickers:
            self._tickers.add(ticker)
            self._prices[ticker] = SEED_PRICES.get(ticker, DEFAULT_PRICE)

    async def remove_ticker(self, ticker: str) -> None:
        """Remove a ticker from the simulation."""
        self._tickers.discard(ticker)
        self._prices.pop(ticker, None)

    def get_latest_prices(self) -> dict[str, PriceUpdate]:
        return self._cache.get_all()

    def get_price(self, ticker: str) -> Optional[PriceUpdate]:
        return self._cache.get(ticker)

    def _next_price(self, ticker: str, current_price: float, shared_noise: float) -> float:
        """Calculate the next GBM price step."""
        z = _get_correlation_factor(ticker, shared_noise)
        drift = (ANNUAL_DRIFT - 0.5 * ANNUAL_VOLATILITY ** 2) * self._dt
        diffusion = ANNUAL_VOLATILITY * math.sqrt(self._dt) * z
        new_price = current_price * math.exp(drift + diffusion)

        # Random spike event
        if random.random() < EVENT_PROBABILITY:
            direction = 1 if random.random() > 0.5 else -1
            magnitude = random.uniform(EVENT_MIN_MOVE, EVENT_MAX_MOVE)
            new_price *= (1 + direction * magnitude)

        # Price floor: never go below $0.01
        return max(0.01, new_price)

    async def _run(self) -> None:
        """Main simulation loop."""
        while self._running:
            now = datetime.now(timezone.utc)
            # Shared market noise (correlated moves across groups)
            shared_noise = random.gauss(0, 1)

            for ticker in list(self._tickers):
                current = self._prices.get(ticker, SEED_PRICES.get(ticker, DEFAULT_PRICE))
                new_price = self._next_price(ticker, current, shared_noise)
                update = PriceUpdate(
                    ticker=ticker,
                    price=new_price,
                    previous_price=current,
                    timestamp=now,
                )
                self._prices[ticker] = new_price
                await self._cache.update(update)

            await asyncio.sleep(self._update_interval)
