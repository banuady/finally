"""Massive (Polygon.io) API client for real market data."""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx

from .interface import MarketDataProvider, PriceUpdate
from .cache import PriceCache

logger = logging.getLogger(__name__)

# Massive API base URL (Polygon.io-compatible)
MASSIVE_BASE_URL = "https://api.polygon.io"

# Default poll interval for free tier (5 calls/min → 1 call per 12s, use 15s)
DEFAULT_POLL_INTERVAL = 15.0


class MassiveAPIClient(MarketDataProvider):
    """
    Fetches real market data from the Massive (Polygon.io) REST API.

    Polls the snapshot endpoint for all tracked tickers on a configurable
    interval. Implements the same MarketDataProvider interface as the simulator.
    """

    def __init__(
        self,
        api_key: str,
        cache: PriceCache,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        base_url: str = MASSIVE_BASE_URL,
    ) -> None:
        self._api_key = api_key
        self._cache = cache
        self._poll_interval = poll_interval
        self._base_url = base_url.rstrip("/")
        self._tickers: set[str] = set()
        self._previous_prices: dict[str, float] = {}
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._client: Optional[httpx.AsyncClient] = None

    async def start(self, tickers: list[str]) -> None:
        """Start polling for the given tickers."""
        for ticker in tickers:
            self._tickers.add(ticker)

        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={"Authorization": f"Bearer {self._api_key}"},
            timeout=10.0,
        )
        self._running = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Stop polling and close HTTP client."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._client:
            await self._client.aclose()

    async def add_ticker(self, ticker: str) -> None:
        """Add a ticker to the polling set."""
        self._tickers.add(ticker)

    async def remove_ticker(self, ticker: str) -> None:
        """Remove a ticker from the polling set."""
        self._tickers.discard(ticker)
        self._previous_prices.pop(ticker, None)

    def get_latest_prices(self) -> dict[str, PriceUpdate]:
        return self._cache.get_all()

    def get_price(self, ticker: str) -> Optional[PriceUpdate]:
        return self._cache.get(ticker)

    async def _fetch_snapshots(self, tickers: list[str]) -> list[dict]:
        """
        Fetch snapshot data from the Massive/Polygon API.

        Uses the /v2/snapshot/locale/us/markets/stocks/tickers endpoint
        which returns current price data for multiple tickers in one call.
        """
        if not tickers or not self._client:
            return []

        ticker_param = ",".join(tickers)
        try:
            response = await self._client.get(
                "/v2/snapshot/locale/us/markets/stocks/tickers",
                params={"tickers": ticker_param, "include_otc": "false"},
            )
            response.raise_for_status()
            data = response.json()
            return data.get("tickers", [])
        except httpx.HTTPStatusError as e:
            logger.error("Massive API HTTP error %s: %s", e.response.status_code, e.response.text)
            return []
        except httpx.RequestError as e:
            logger.error("Massive API request error: %s", e)
            return []
        except Exception as e:
            logger.error("Unexpected error fetching Massive data: %s", e)
            return []

    def _parse_snapshot(self, raw: dict) -> Optional[PriceUpdate]:
        """
        Parse a single ticker snapshot from the Polygon API response.

        Expected structure:
        {
            "ticker": "AAPL",
            "day": {"c": 190.5, ...},
            "lastTrade": {"p": 190.5},
            "prevDay": {"c": 188.0, ...},
            ...
        }
        """
        try:
            ticker = raw.get("ticker", "")
            if not ticker:
                return None

            # Try to get current price from lastTrade, fallback to day close
            last_trade = raw.get("lastTrade", {})
            day = raw.get("day", {})
            prev_day = raw.get("prevDay", {})

            current_price = last_trade.get("p") or day.get("c")
            if not current_price:
                return None

            current_price = float(current_price)

            # Previous price: use previous_prices cache or prevDay close
            previous_price = self._previous_prices.get(ticker)
            if previous_price is None:
                previous_price = float(prev_day.get("c", current_price))

            return PriceUpdate(
                ticker=ticker,
                price=current_price,
                previous_price=previous_price,
                timestamp=datetime.now(timezone.utc),
            )
        except (KeyError, TypeError, ValueError) as e:
            logger.warning("Failed to parse snapshot for %s: %s", raw.get("ticker"), e)
            return None

    async def _poll(self) -> None:
        """Fetch prices for all tracked tickers and update the cache."""
        tickers = list(self._tickers)
        if not tickers:
            return

        snapshots = await self._fetch_snapshots(tickers)
        for raw in snapshots:
            update = self._parse_snapshot(raw)
            if update:
                self._previous_prices[update.ticker] = update.price
                await self._cache.update(update)

    async def _run(self) -> None:
        """Main polling loop."""
        # Initial fetch immediately
        await self._poll()

        while self._running:
            await asyncio.sleep(self._poll_interval)
            if self._running:
                await self._poll()
