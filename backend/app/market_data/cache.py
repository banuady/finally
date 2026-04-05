"""In-memory price cache shared between market data provider and SSE streams."""
import asyncio
from datetime import datetime
from typing import Optional
from .interface import PriceUpdate


class PriceCache:
    """Thread-safe in-memory cache of the latest price for each ticker."""

    def __init__(self) -> None:
        self._prices: dict[str, PriceUpdate] = {}
        self._lock = asyncio.Lock()
        self._subscribers: list[asyncio.Queue] = []

    async def update(self, update: PriceUpdate) -> None:
        """Update the price for a ticker and notify subscribers."""
        async with self._lock:
            self._prices[update.ticker] = update
            for queue in self._subscribers:
                try:
                    queue.put_nowait(update)
                except asyncio.QueueFull:
                    pass  # Drop update if subscriber is slow

    def get(self, ticker: str) -> Optional[PriceUpdate]:
        """Get the latest price for a ticker (non-blocking)."""
        return self._prices.get(ticker)

    def get_all(self) -> dict[str, PriceUpdate]:
        """Get the latest prices for all tracked tickers (non-blocking)."""
        return dict(self._prices)

    def subscribe(self) -> asyncio.Queue:
        """Subscribe to price updates. Returns a queue that receives PriceUpdate objects."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        """Unsubscribe from price updates."""
        try:
            self._subscribers.remove(queue)
        except ValueError:
            pass

    def clear(self) -> None:
        """Clear all cached prices."""
        self._prices.clear()
