# Market Data Interface

This document defines the unified Python interface for market data in FinAlly. All code that reads prices — SSE streaming, portfolio valuation, chat context — goes through this interface. The backing implementation (simulator or Massive API) is selected at startup based on the `MASSIVE_API_KEY` environment variable.

---

## Design Goals

- **Single interface**: callers never know or care which provider is active
- **Async throughout**: non-blocking; compatible with FastAPI's event loop
- **Shared price cache**: one background task writes; many readers (SSE, portfolio, chat) read
- **Dynamic watchlist**: the interface can add/remove tickers at runtime without restarting
- **Graceful degradation**: if Massive fails, the cache returns the last known price

---

## Canonical Price Record

Every price update — regardless of source — is normalized into this dataclass:

```python
from dataclasses import dataclass, field
from datetime import datetime

@dataclass
class PriceRecord:
    ticker: str
    price: float           # Current/last trade price
    prev_price: float      # Price from the previous update cycle (for flash direction)
    prev_close: float      # Previous day's closing price (for daily change %)
    change_pct: float      # (price - prev_close) / prev_close * 100
    timestamp: datetime    # When this price was recorded
    volume: float = 0.0    # Today's volume (0 if not available)
```

---

## Abstract Base Class

```python
from abc import ABC, abstractmethod

class MarketDataProvider(ABC):
    """
    Abstract interface for market data.
    Subclasses implement start(), stop(), and add_ticker()/remove_ticker().
    Prices are written to the shared PriceCache — callers read from there.
    """

    def __init__(self, cache: "PriceCache"):
        self._cache = cache

    @abstractmethod
    async def start(self) -> None:
        """Begin producing price data. Called once on application startup."""
        ...

    @abstractmethod
    async def stop(self) -> None:
        """Stop producing price data. Called on application shutdown."""
        ...

    @abstractmethod
    def add_ticker(self, ticker: str) -> None:
        """Add a ticker to the active set. Takes effect on next update cycle."""
        ...

    @abstractmethod
    def remove_ticker(self, ticker: str) -> None:
        """Remove a ticker from the active set."""
        ...

    @abstractmethod
    def get_tickers(self) -> list[str]:
        """Return the currently tracked tickers."""
        ...
```

---

## Price Cache

The cache is the shared read model. All SSE endpoints, portfolio calculations, and chat context read from it. The provider writes to it; nothing else does.

```python
import asyncio
from datetime import datetime, timezone

class PriceCache:
    """
    Thread-safe, in-memory price cache.
    One writer (the market data provider background task).
    Many readers (SSE streams, portfolio endpoints, chat handler).
    """

    def __init__(self):
        self._prices: dict[str, PriceRecord] = {}
        self._lock = asyncio.Lock()
        # Subscribers: each SSE connection gets a Queue to receive updates
        self._subscribers: list[asyncio.Queue] = []

    async def update(self, record: PriceRecord) -> None:
        async with self._lock:
            self._prices[record.ticker] = record
        # Notify all SSE subscribers
        for q in self._subscribers:
            await q.put(record)

    def get(self, ticker: str) -> PriceRecord | None:
        return self._prices.get(ticker)

    def get_all(self) -> dict[str, PriceRecord]:
        return dict(self._prices)

    def subscribe(self) -> asyncio.Queue:
        """Register a new SSE subscriber. Returns the queue to read from."""
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        """Remove an SSE subscriber when the connection closes."""
        self._subscribers.discard(q)
```

---

## Provider Selection

At application startup, `create_provider()` reads `MASSIVE_API_KEY` from the environment and returns the appropriate implementation. The rest of the application only ever sees `MarketDataProvider`.

```python
import os

def create_provider(cache: PriceCache, initial_tickers: list[str]) -> MarketDataProvider:
    """
    Factory function. Returns the Massive client if MASSIVE_API_KEY is set,
    otherwise returns the simulator.
    """
    api_key = os.getenv("MASSIVE_API_KEY", "").strip()
    if api_key:
        from .massive_client import MassiveMarketDataProvider
        return MassiveMarketDataProvider(cache, initial_tickers, api_key)
    else:
        from .simulator import SimulatorMarketDataProvider
        return SimulatorMarketDataProvider(cache, initial_tickers)
```

---

## Massive API Client Implementation

```python
import asyncio
import httpx
from datetime import datetime, timezone

class MassiveMarketDataProvider(MarketDataProvider):
    """
    Polls the Massive multi-ticker snapshot endpoint.
    One HTTP call per polling cycle, regardless of watchlist size.
    """

    BASE_URL = "https://api.massive.com"
    POLL_INTERVAL = 15.0  # seconds (free tier safe; reduce to 5s on paid tiers)

    def __init__(self, cache: PriceCache, initial_tickers: list[str], api_key: str):
        super().__init__(cache)
        self._api_key = api_key
        self._tickers: set[str] = set(initial_tickers)
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def add_ticker(self, ticker: str) -> None:
        self._tickers.add(ticker.upper())

    def remove_ticker(self, ticker: str) -> None:
        self._tickers.discard(ticker.upper())

    def get_tickers(self) -> list[str]:
        return sorted(self._tickers)

    async def _poll_loop(self) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            while True:
                if self._tickers:
                    await self._fetch_and_update(client)
                await asyncio.sleep(self.POLL_INTERVAL)

    async def _fetch_and_update(self, client: httpx.AsyncClient) -> None:
        url = f"{self.BASE_URL}/v2/snapshot/locale/us/markets/stocks/tickers"
        params = {"tickers": ",".join(sorted(self._tickers))}
        headers = {"Authorization": f"Bearer {self._api_key}"}

        try:
            resp = await client.get(url, params=params, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, Exception):
            return  # Keep serving cached data on error

        for snap in data.get("tickers", []):
            record = self._parse_snapshot(snap)
            if record:
                await self._cache.update(record)

    def _parse_snapshot(self, snap: dict) -> PriceRecord | None:
        ticker = snap.get("ticker")
        if not ticker:
            return None

        # Prefer last trade price; fall back to day close
        last_trade = snap.get("lastTrade", {})
        price = last_trade.get("p") or snap.get("day", {}).get("c")
        if price is None:
            return None

        prev_close = snap.get("prevDay", {}).get("c", price)
        change_pct = snap.get("todaysChangePerc", 0.0)
        volume = snap.get("day", {}).get("v", 0.0)

        # prev_price: what was in the cache before this update
        existing = self._cache.get(ticker)
        prev_price = existing.price if existing else price

        return PriceRecord(
            ticker=ticker,
            price=price,
            prev_price=prev_price,
            prev_close=prev_close,
            change_pct=change_pct,
            timestamp=datetime.now(timezone.utc),
            volume=volume,
        )
```

---

## Simulator Implementation (Stub)

The simulator conforms to the same interface. See `MARKET_SIMULATOR.md` for full implementation details.

```python
class SimulatorMarketDataProvider(MarketDataProvider):
    """
    GBM-based price simulator. See MARKET_SIMULATOR.md for implementation.
    """

    UPDATE_INTERVAL = 0.5  # seconds

    def __init__(self, cache: PriceCache, initial_tickers: list[str]):
        super().__init__(cache)
        self._tickers: set[str] = set(initial_tickers)
        self._task: asyncio.Task | None = None
        # State initialized from MARKET_SIMULATOR.md seed prices

    async def start(self) -> None:
        self._task = asyncio.create_task(self._simulate_loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def add_ticker(self, ticker: str) -> None:
        self._tickers.add(ticker.upper())

    def remove_ticker(self, ticker: str) -> None:
        self._tickers.discard(ticker.upper())

    def get_tickers(self) -> list[str]:
        return sorted(self._tickers)

    async def _simulate_loop(self) -> None:
        # Full implementation in MARKET_SIMULATOR.md
        ...
```

---

## FastAPI Integration

```python
# backend/main.py (startup/shutdown lifecycle)
from contextlib import asynccontextmanager
from fastapi import FastAPI

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    initial_tickers = await db.get_watchlist_tickers()
    provider = create_provider(price_cache, initial_tickers)
    app.state.market_provider = provider
    await provider.start()

    yield  # Application runs

    # Shutdown
    await provider.stop()

app = FastAPI(lifespan=lifespan)
```

```python
# backend/routers/watchlist.py — keeping provider in sync
@router.post("/api/watchlist")
async def add_ticker(body: AddTickerRequest, request: Request):
    ticker = body.ticker.upper()
    await db.add_watchlist_ticker(ticker)
    request.app.state.market_provider.add_ticker(ticker)
    return {"ticker": ticker}

@router.delete("/api/watchlist/{ticker}")
async def remove_ticker(ticker: str, request: Request):
    ticker = ticker.upper()
    await db.remove_watchlist_ticker(ticker)
    request.app.state.market_provider.remove_ticker(ticker)
    return {"ticker": ticker}
```

---

## SSE Endpoint

The SSE stream reads from the `PriceCache` subscriber queue. This decouples streaming from the provider implementation entirely.

```python
import asyncio
import json
from fastapi import Request
from fastapi.responses import StreamingResponse

@router.get("/api/stream/prices")
async def stream_prices(request: Request):
    cache: PriceCache = request.app.state.price_cache

    async def event_generator():
        q = cache.subscribe()
        try:
            # Send current snapshot immediately on connect
            for record in cache.get_all().values():
                yield _format_sse(record)

            while True:
                if await request.is_disconnected():
                    break
                try:
                    record: PriceRecord = await asyncio.wait_for(q.get(), timeout=30.0)
                    yield _format_sse(record)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"  # SSE comment to prevent proxy timeouts
        finally:
            cache.unsubscribe(q)

    return StreamingResponse(event_generator(), media_type="text/event-stream")

def _format_sse(record: PriceRecord) -> str:
    data = {
        "ticker": record.ticker,
        "price": record.price,
        "prev_price": record.prev_price,
        "prev_close": record.prev_close,
        "change_pct": round(record.change_pct, 4),
        "direction": "up" if record.price >= record.prev_price else "down",
        "timestamp": record.timestamp.isoformat(),
    }
    return f"data: {json.dumps(data)}\n\n"
```

---

## GET /api/watchlist Response Shape

The watchlist endpoint enriches DB ticker data with live prices from the cache:

```python
@router.get("/api/watchlist")
async def get_watchlist(request: Request):
    tickers = await db.get_watchlist_tickers()
    cache: PriceCache = request.app.state.price_cache
    items = []
    for ticker in tickers:
        record = cache.get(ticker)
        items.append({
            "ticker": ticker,
            "price": record.price if record else None,
            "change_pct": round(record.change_pct, 4) if record else None,
            "prev_close": record.prev_close if record else None,
        })
    return {"watchlist": items}
```

---

## GET /api/portfolio Response Shape

For clarity across frontend and backend agents, the portfolio endpoint returns:

```json
{
  "cash_balance": 7234.50,
  "total_value": 12891.30,
  "positions_value": 5656.80,
  "total_pnl": 2891.30,
  "total_pnl_pct": 28.91,
  "positions": [
    {
      "ticker": "AAPL",
      "quantity": 10,
      "avg_cost": 185.40,
      "current_price": 192.30,
      "position_value": 1923.00,
      "unrealized_pnl": 69.00,
      "unrealized_pnl_pct": 3.72
    }
  ]
}
```
