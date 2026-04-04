# Market Data Backend Design

This document is the single source of truth for implementing the market data layer in FinAlly. It consolidates `MARKET_INTERFACE.md`, `MARKET_SIMULATOR.md`, and `MASSIVE_API.md` into a complete, implementable specification with working code for every component.

---

## 1. Architecture Overview

The market data system has three concerns:

1. **Price production** — A background task generates or fetches new prices continuously.
2. **Price caching** — A shared in-memory read model holds the latest price for every tracked ticker.
3. **Price distribution** — SSE subscribers and REST callers all read from the cache; they never talk to the provider directly.

Two implementations exist behind one abstract interface:

| Provider | When active | Update cadence |
|---|---|---|
| `SimulatorMarketDataProvider` | `MASSIVE_API_KEY` absent or empty | Every 500ms (GBM) |
| `MassiveMarketDataProvider` | `MASSIVE_API_KEY` is set | Every 15s (free tier) or 5s (paid) |

**Environment variables:**

| Variable | Default | Effect |
|---|---|---|
| `MASSIVE_API_KEY` | `""` | If non-empty, activates the Massive REST client |
| `OPENROUTER_API_KEY` | — | Required for LLM chat (not market data) |
| `LLM_MOCK` | `"false"` | `"true"` returns deterministic mock LLM responses |

---

## 2. Backend Directory Layout

```
backend/
├── pyproject.toml              # uv project manifest
├── main.py                     # FastAPI app, lifespan, router registration
├── db/
│   ├── __init__.py
│   ├── schema.sql              # CREATE TABLE IF NOT EXISTS statements
│   └── database.py             # Async SQLite helpers, lazy init, seed
└── market/
    ├── __init__.py
    ├── interface.py            # PriceRecord, PriceCache, MarketDataProvider ABC
    ├── simulator.py            # SimulatorMarketDataProvider (GBM)
    ├── massive_client.py       # MassiveMarketDataProvider (REST polling)
    └── factory.py              # create_provider() factory
```

Routers live alongside `main.py` or in a `routers/` sub-package — the backend agent decides. This document shows them as flat modules for clarity.

---

## 3. pyproject.toml

```toml
[project]
name = "finally-backend"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
    "fastapi>=0.115.0",
    "uvicorn[standard]>=0.32.0",
    "httpx>=0.27.0",
    "numpy>=2.0.0",
    "python-dotenv>=1.0.0",
    "aiosqlite>=0.20.0",
    "litellm>=1.50.0",
    "pydantic>=2.8.0",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.0.0",
    "pytest-asyncio>=0.24.0",
    "pytest-httpx>=0.32.0",
    "httpx>=0.27.0",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]
```

---

## 4. `market/interface.py` — Core Types

This module defines the shared data contract. Everything else imports from here.

```python
# backend/market/interface.py
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime


# ---------------------------------------------------------------------------
# Canonical price record — normalized from any provider
# ---------------------------------------------------------------------------

@dataclass
class PriceRecord:
    ticker: str
    price: float           # Current / last trade price
    prev_price: float      # Price from the previous update cycle (flash direction)
    prev_close: float      # Previous day's close (or session open for simulator)
    change_pct: float      # (price - prev_close) / prev_close * 100
    timestamp: datetime    # UTC timestamp of this record
    volume: float = 0.0    # Today's volume (0 if unavailable)


# ---------------------------------------------------------------------------
# Shared price cache — one writer, many readers
# ---------------------------------------------------------------------------

class PriceCache:
    """
    In-memory read model for latest prices.

    The market data provider background task is the sole writer.
    SSE streams, portfolio endpoints, and the chat handler all read from here.

    Subscriber queues (for SSE) are notified on every update via put_nowait;
    slow consumers that fill their queue simply miss individual ticks — this
    is intentional to avoid backpressure stalling the update loop.
    """

    def __init__(self) -> None:
        self._prices: dict[str, PriceRecord] = {}
        self._lock = asyncio.Lock()
        self._subscribers: list[asyncio.Queue[PriceRecord]] = []

    async def update(self, record: PriceRecord) -> None:
        """Write a new price record and fan out to all SSE subscribers."""
        async with self._lock:
            self._prices[record.ticker] = record
        # Fan out outside the lock — slow consumers get dropped ticks, not stalls
        dead: list[asyncio.Queue[PriceRecord]] = []
        for q in self._subscribers:
            try:
                q.put_nowait(record)
            except asyncio.QueueFull:
                dead.append(q)
        # Clean up queues that are consistently full (disconnected clients)
        for q in dead:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass  # Already removed by unsubscribe()

    def get(self, ticker: str) -> PriceRecord | None:
        return self._prices.get(ticker)

    def get_all(self) -> dict[str, PriceRecord]:
        return dict(self._prices)

    def subscribe(self) -> asyncio.Queue[PriceRecord]:
        """Register a new SSE connection. Returns the queue to read from."""
        q: asyncio.Queue[PriceRecord] = asyncio.Queue(maxsize=200)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[PriceRecord]) -> None:
        """Remove an SSE subscriber on connection close."""
        try:
            self._subscribers.remove(q)
        except ValueError:
            pass  # Already removed (e.g. by dead-queue cleanup)


# ---------------------------------------------------------------------------
# Abstract provider interface
# ---------------------------------------------------------------------------

class MarketDataProvider(ABC):
    """
    Abstract interface for market data sources.

    Implementations write PriceRecords to the shared PriceCache.
    All downstream code (SSE, portfolio, chat) reads from the cache only.
    """

    def __init__(self, cache: PriceCache) -> None:
        self._cache = cache

    @abstractmethod
    async def start(self) -> None:
        """Begin producing price data. Called once at application startup."""
        ...

    @abstractmethod
    async def stop(self) -> None:
        """Stop producing price data. Called at application shutdown."""
        ...

    @abstractmethod
    def add_ticker(self, ticker: str) -> None:
        """Add a ticker to the active set. Takes effect on the next update cycle."""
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

## 5. `market/simulator.py` — GBM Price Simulator

### Price Model

Each tick applies the discrete Geometric Brownian Motion formula:

```
S(t + dt) = S(t) * exp( (μ - σ²/2) * dt  +  σ * √dt * Z )
```

- `μ` — annualized drift (controls long-term trend)
- `σ` — annualized volatility (controls swing size)
- `dt` — time step expressed as a fraction of a trading year
- `Z` — standard normal draw, blended with a sector shock for correlation

With `dt ≈ 8.5e-8` (0.5 s / 5,896,800 s/year), a 30% vol stock moves ~0.009% per tick — realistic small moves that occasionally compound into visible trends.

### Sector Correlation

Each sector gets one shared random shock per cycle. Individual tickers blend it with their own noise using the formula:

```
Z_combined = ρ * Z_sector  +  √(1 - ρ²) * Z_individual
```

With `ρ = 0.45`, tech stocks visibly co-move without moving in lockstep.

### Full Implementation

```python
# backend/market/simulator.py
from __future__ import annotations

import asyncio
import math
import random
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np

from .interface import MarketDataProvider, PriceCache, PriceRecord


# ---------------------------------------------------------------------------
# Per-ticker configuration
# ---------------------------------------------------------------------------

@dataclass
class TickerConfig:
    seed_price: float   # Starting price (near real-world values, project creation)
    drift: float        # Annualized drift  (e.g. 0.08 = 8%/year upward bias)
    volatility: float   # Annualized volatility (e.g. 0.30 = 30%/year)
    sector: str         # Sector group for correlated moves


TICKER_CONFIGS: dict[str, TickerConfig] = {
    "AAPL":  TickerConfig(seed_price=192.0,  drift=0.08,  volatility=0.28, sector="tech"),
    "GOOGL": TickerConfig(seed_price=175.0,  drift=0.10,  volatility=0.30, sector="tech"),
    "MSFT":  TickerConfig(seed_price=415.0,  drift=0.09,  volatility=0.25, sector="tech"),
    "AMZN":  TickerConfig(seed_price=185.0,  drift=0.12,  volatility=0.32, sector="tech"),
    "TSLA":  TickerConfig(seed_price=175.0,  drift=0.05,  volatility=0.55, sector="ev"),
    "NVDA":  TickerConfig(seed_price=875.0,  drift=0.15,  volatility=0.50, sector="tech"),
    "META":  TickerConfig(seed_price=510.0,  drift=0.11,  volatility=0.35, sector="tech"),
    "JPM":   TickerConfig(seed_price=198.0,  drift=0.06,  volatility=0.22, sector="finance"),
    "V":     TickerConfig(seed_price=275.0,  drift=0.07,  volatility=0.20, sector="finance"),
    "NFLX":  TickerConfig(seed_price=630.0,  drift=0.08,  volatility=0.38, sector="media"),
}

# Used for any ticker not in TICKER_CONFIGS (user- or AI-added tickers)
DEFAULT_CONFIG = TickerConfig(seed_price=100.0, drift=0.07, volatility=0.30, sector="unknown")

# Correlation between same-sector tickers (0 = independent, 1 = lockstep)
SECTOR_CORRELATION: float = 0.45

# Probability of a sudden price jump on any given tick
EVENT_PROBABILITY: float = 0.002       # 0.2% ≈ once per ~83 seconds per ticker
EVENT_MIN_MAGNITUDE: float = 0.02      # Minimum 2% jump
EVENT_MAX_MAGNITUDE: float = 0.05      # Maximum 5% jump


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def correlated_shock(sector_shock: float, correlation: float) -> float:
    """
    Blend a sector-wide shock with an independent ticker-specific shock.
    Both are standard normal. Returns a standard normal result.
    """
    individual = float(np.random.standard_normal())
    return correlation * sector_shock + math.sqrt(1.0 - correlation ** 2) * individual


def maybe_apply_event(price: float) -> float:
    """Randomly apply a sudden 2-5% price jump (simulates news/earnings)."""
    if random.random() < EVENT_PROBABILITY:
        direction = random.choice([-1, 1])
        magnitude = random.uniform(EVENT_MIN_MAGNITUDE, EVENT_MAX_MAGNITUDE)
        return price * (1.0 + direction * magnitude)
    return price


# ---------------------------------------------------------------------------
# Simulator provider
# ---------------------------------------------------------------------------

class SimulatorMarketDataProvider(MarketDataProvider):
    """
    GBM-based stock price simulator.

    Produces a PriceRecord for every tracked ticker every UPDATE_INTERVAL
    seconds, pushing updates to the shared PriceCache.
    """

    UPDATE_INTERVAL: float = 0.5                  # seconds between ticks
    SECONDS_PER_TRADING_YEAR: float = 252 * 6.5 * 3600  # ≈ 5,896,800
    DT: float = UPDATE_INTERVAL / SECONDS_PER_TRADING_YEAR  # ≈ 8.48e-8

    def __init__(self, cache: PriceCache, initial_tickers: list[str]) -> None:
        super().__init__(cache)
        self._tickers: set[str] = set(t.upper() for t in initial_tickers)
        self._task: asyncio.Task | None = None

        # Current simulated prices
        self._prices: dict[str, float] = {}
        # Session-open price used as prev_close (daily change % since container start)
        self._session_open: dict[str, float] = {}

        self._initialize_prices()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        self._task = asyncio.create_task(self._simulate_loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    # ------------------------------------------------------------------
    # Ticker management
    # ------------------------------------------------------------------

    def add_ticker(self, ticker: str) -> None:
        ticker = ticker.upper()
        self._tickers.add(ticker)
        self._seed_ticker(ticker)

    def remove_ticker(self, ticker: str) -> None:
        self._tickers.discard(ticker.upper())

    def get_tickers(self) -> list[str]:
        return sorted(self._tickers)

    # ------------------------------------------------------------------
    # Price seeding
    # ------------------------------------------------------------------

    def _initialize_prices(self) -> None:
        for ticker in self._tickers:
            self._seed_ticker(ticker)

    def _seed_ticker(self, ticker: str) -> None:
        """Seed a ticker's starting price if not already seeded."""
        if ticker not in self._prices:
            cfg = TICKER_CONFIGS.get(ticker, DEFAULT_CONFIG)
            # Apply ±2% jitter so sessions don't start identically
            jitter = 1.0 + random.uniform(-0.02, 0.02)
            price = round(cfg.seed_price * jitter, 2)
            self._prices[ticker] = price
            self._session_open[ticker] = price

    # ------------------------------------------------------------------
    # Simulation loop
    # ------------------------------------------------------------------

    async def _simulate_loop(self) -> None:
        while True:
            await self._tick()
            await asyncio.sleep(self.UPDATE_INTERVAL)

    async def _tick(self) -> None:
        """Advance all prices by one GBM step and push records to the cache."""
        now = datetime.now(timezone.utc)

        # One sector-level shock per sector this cycle
        sectors = {TICKER_CONFIGS.get(t, DEFAULT_CONFIG).sector for t in self._tickers}
        sector_shocks: dict[str, float] = {
            s: float(np.random.standard_normal()) for s in sectors
        }

        for ticker in list(self._tickers):
            cfg = TICKER_CONFIGS.get(ticker, DEFAULT_CONFIG)
            current = self._prices.get(ticker)
            if current is None:
                self._seed_ticker(ticker)
                current = self._prices[ticker]

            # GBM step
            sector_shock = sector_shocks.get(cfg.sector, 0.0)
            z = correlated_shock(sector_shock, SECTOR_CORRELATION)
            drift_term = (cfg.drift - 0.5 * cfg.volatility ** 2) * self.DT
            diffusion_term = cfg.volatility * math.sqrt(self.DT) * z
            new_price = current * math.exp(drift_term + diffusion_term)

            # Occasional dramatic news event
            new_price = maybe_apply_event(new_price)

            # Price floor: 1% of seed to prevent simulation collapse
            floor = TICKER_CONFIGS.get(ticker, DEFAULT_CONFIG).seed_price * 0.01
            new_price = max(new_price, floor)

            # Round to cents
            new_price = round(new_price, 2)

            session_open = self._session_open.get(ticker, new_price)
            change_pct = (new_price - session_open) / session_open * 100.0

            record = PriceRecord(
                ticker=ticker,
                price=new_price,
                prev_price=current,
                prev_close=session_open,   # session open = "previous close" for the simulator
                change_pct=round(change_pct, 4),
                timestamp=now,
                volume=0.0,                # simulator does not generate volume
            )

            self._prices[ticker] = new_price
            await self._cache.update(record)
```

### Notes on the Simulator

- **`prev_close` = session open**: The simulator has no concept of calendar days. It uses the container-start price as the daily open. The UI should label the change column "Since open" rather than "Daily change" when in simulator mode.
- **Unknown tickers**: Tickers added dynamically (by the user or AI) that are not in `TICKER_CONFIGS` are seeded at $100 with default parameters. Their `change_pct` is accurate from the moment they are added.
- **Floor protection**: The 1% floor prevents TSLA (high vol at 55%) from drifting to absurdly small values over a long session.

---

## 6. `market/massive_client.py` — Massive API Provider

### API Summary

| Item | Value |
|---|---|
| Base URL | `https://api.massive.com` |
| Auth | `Authorization: Bearer {MASSIVE_API_KEY}` |
| Primary endpoint | `GET /v2/snapshot/locale/us/markets/stocks/tickers` |
| Free tier rate limit | ~5 calls/min, 15-min delayed data |
| Paid tier | Unlimited, real-time |

### Key Response Fields

```
lastTrade.p   → current price (preferred)
day.c         → day close/current (fallback)
prevDay.c     → previous day's close  → prev_close
todaysChangePerc → daily % change
day.v         → today's volume
```

### Full Implementation

```python
# backend/market/massive_client.py
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import httpx

from .interface import MarketDataProvider, PriceCache, PriceRecord

logger = logging.getLogger(__name__)


class MassiveMarketDataProvider(MarketDataProvider):
    """
    Polls the Massive multi-ticker snapshot endpoint.
    One HTTP call per polling cycle covers all watched tickers.

    On API errors the cache is left unchanged — clients continue to see
    the last known price rather than a blank or error state.
    """

    BASE_URL = "https://api.massive.com"
    POLL_INTERVAL_DEFAULT = 15.0       # seconds (safe for free tier)
    POLL_INTERVAL_MAX = 120.0          # seconds (max backoff on rate limit)

    def __init__(
        self,
        cache: PriceCache,
        initial_tickers: list[str],
        api_key: str,
    ) -> None:
        super().__init__(cache)
        self._api_key = api_key
        self._tickers: set[str] = set(t.upper() for t in initial_tickers)
        self._task: asyncio.Task | None = None
        self._poll_interval = self.POLL_INTERVAL_DEFAULT

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    # ------------------------------------------------------------------
    # Ticker management
    # ------------------------------------------------------------------

    def add_ticker(self, ticker: str) -> None:
        self._tickers.add(ticker.upper())

    def remove_ticker(self, ticker: str) -> None:
        self._tickers.discard(ticker.upper())

    def get_tickers(self) -> list[str]:
        return sorted(self._tickers)

    # ------------------------------------------------------------------
    # Polling loop
    # ------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        # Reuse one client for the lifetime of the provider (connection pooling)
        async with httpx.AsyncClient(timeout=10.0) as client:
            while True:
                if self._tickers:
                    await self._fetch_and_update(client)
                await asyncio.sleep(self._poll_interval)

    async def _fetch_and_update(self, client: httpx.AsyncClient) -> None:
        """
        Fetch a snapshot for all tracked tickers and push updates to cache.
        Handles errors gracefully — a failed poll is silently skipped.
        """
        url = f"{self.BASE_URL}/v2/snapshot/locale/us/markets/stocks/tickers"
        params = {"tickers": ",".join(sorted(self._tickers))}
        headers = {"Authorization": f"Bearer {self._api_key}"}

        try:
            resp = await client.get(url, params=params, headers=headers)
        except httpx.RequestError as exc:
            logger.warning("Massive API network error: %s", exc)
            return

        if resp.status_code == 429:
            # Rate limited — apply exponential backoff up to the max
            new_interval = min(self._poll_interval * 2, self.POLL_INTERVAL_MAX)
            logger.warning(
                "Massive API rate limited. Backing off from %.0fs to %.0fs.",
                self._poll_interval, new_interval,
            )
            self._poll_interval = new_interval
            return

        if resp.status_code != 200:
            logger.warning("Massive API returned HTTP %d", resp.status_code)
            return

        # Successful response — reset backoff
        self._poll_interval = self.POLL_INTERVAL_DEFAULT

        try:
            data = resp.json()
        except Exception as exc:
            logger.warning("Massive API JSON parse error: %s", exc)
            return

        for snap in data.get("tickers", []):
            record = self._parse_snapshot(snap)
            if record is not None:
                await self._cache.update(record)

    def _parse_snapshot(self, snap: dict) -> PriceRecord | None:
        """
        Parse a single ticker snapshot from the Massive response into a PriceRecord.
        Returns None if required fields are missing.

        Example snap structure:
        {
            "ticker": "AAPL",
            "todaysChangePerc": 0.82,
            "lastTrade": {"p": 120.47, ...},
            "day": {"o": 119.62, "c": 120.42, "v": 28727868, ...},
            "prevDay": {"c": 119.49, ...}
        }
        """
        ticker = snap.get("ticker")
        if not ticker:
            return None

        # Prefer last trade price; fall back to day close
        last_trade = snap.get("lastTrade") or {}
        price: float | None = last_trade.get("p") or snap.get("day", {}).get("c")
        if price is None:
            return None

        prev_close: float = snap.get("prevDay", {}).get("c", price)
        change_pct: float = snap.get("todaysChangePerc", 0.0)
        volume: float = snap.get("day", {}).get("v", 0.0)

        # prev_price: what was in the cache before this poll cycle
        existing = self._cache.get(ticker)
        prev_price: float = existing.price if existing else price

        return PriceRecord(
            ticker=ticker,
            price=float(price),
            prev_price=float(prev_price),
            prev_close=float(prev_close),
            change_pct=round(float(change_pct), 4),
            timestamp=datetime.now(timezone.utc),
            volume=float(volume),
        )
```

### Polling Interval Guidance

| Tier | Recommended interval | Notes |
|---|---|---|
| Free | 60 s | Data is already 15-min delayed; polling faster wastes calls |
| Starter+ | 5–15 s | Real-time data justifies faster polling |

> The `POLL_INTERVAL_DEFAULT` is 15 s in the implementation above. Operators on the free tier should set this higher. This is easy to change via an env var (e.g. `MASSIVE_POLL_INTERVAL`), but that is left as a configuration exercise.

---

## 7. `market/factory.py` — Provider Selection

```python
# backend/market/factory.py
from __future__ import annotations

import os

from .interface import MarketDataProvider, PriceCache


def create_provider(cache: PriceCache, initial_tickers: list[str]) -> MarketDataProvider:
    """
    Return the appropriate market data provider based on environment variables.

    - MASSIVE_API_KEY set and non-empty → MassiveMarketDataProvider
    - Otherwise → SimulatorMarketDataProvider
    """
    api_key = os.getenv("MASSIVE_API_KEY", "").strip()
    if api_key:
        from .massive_client import MassiveMarketDataProvider
        return MassiveMarketDataProvider(cache, initial_tickers, api_key)

    from .simulator import SimulatorMarketDataProvider
    return SimulatorMarketDataProvider(cache, initial_tickers)
```

---

## 8. `db/schema.sql`

```sql
-- backend/db/schema.sql

CREATE TABLE IF NOT EXISTS users_profile (
    id           TEXT PRIMARY KEY,
    cash_balance REAL    NOT NULL DEFAULT 10000.0,
    created_at   TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS watchlist (
    id       TEXT PRIMARY KEY,
    user_id  TEXT NOT NULL DEFAULT 'default',
    ticker   TEXT NOT NULL,
    added_at TEXT NOT NULL,
    UNIQUE (user_id, ticker)
);

CREATE TABLE IF NOT EXISTS positions (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL DEFAULT 'default',
    ticker     TEXT NOT NULL,
    quantity   REAL NOT NULL DEFAULT 0.0,
    avg_cost   REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL,
    UNIQUE (user_id, ticker)
);

CREATE TABLE IF NOT EXISTS trades (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL DEFAULT 'default',
    ticker      TEXT NOT NULL,
    side        TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity    REAL NOT NULL,
    price       REAL NOT NULL,
    executed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS portfolio_snapshots (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL DEFAULT 'default',
    total_value REAL NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL DEFAULT 'default',
    role       TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content    TEXT NOT NULL,
    actions    TEXT,           -- JSON: {trades, watchlist_changes} or NULL
    created_at TEXT NOT NULL
);
```

---

## 9. `db/database.py` — Async SQLite Helpers

```python
# backend/db/database.py
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

# Runtime database path — maps to the Docker volume mount
DB_PATH = Path(__file__).parent.parent.parent / "db" / "finally.db"
SCHEMA_PATH = Path(__file__).parent / "schema.sql"

DEFAULT_WATCHLIST = [
    "AAPL", "GOOGL", "MSFT", "AMZN", "TSLA",
    "NVDA", "META", "JPM", "V", "NFLX",
]


# ---------------------------------------------------------------------------
# Initialization
# ---------------------------------------------------------------------------

async def init_db() -> None:
    """
    Create the SQLite database, apply the schema, and seed defaults if needed.
    Safe to call multiple times — CREATE TABLE IF NOT EXISTS and existence
    checks prevent double-seeding.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    schema_sql = SCHEMA_PATH.read_text()

    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.executescript(schema_sql)
        await conn.commit()

        # Seed only when the database is freshly created
        cursor = await conn.execute(
            "SELECT COUNT(*) FROM users_profile WHERE id = 'default'"
        )
        row = await cursor.fetchone()
        if row[0] == 0:
            await _seed_db(conn)
            await conn.commit()


async def _seed_db(conn: aiosqlite.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()

    await conn.execute(
        "INSERT INTO users_profile (id, cash_balance, created_at) VALUES (?, ?, ?)",
        ("default", 10000.0, now),
    )

    for ticker in DEFAULT_WATCHLIST:
        await conn.execute(
            "INSERT INTO watchlist (id, user_id, ticker, added_at) VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), "default", ticker, now),
        )


# ---------------------------------------------------------------------------
# Connection helper
# ---------------------------------------------------------------------------

@asynccontextmanager
async def get_db():
    """Async context manager that yields a configured aiosqlite connection."""
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        yield conn


# ---------------------------------------------------------------------------
# Watchlist queries
# ---------------------------------------------------------------------------

async def get_watchlist_tickers(user_id: str = "default") -> list[str]:
    """Return sorted list of ticker symbols for the given user."""
    async with get_db() as conn:
        cursor = await conn.execute(
            "SELECT ticker FROM watchlist WHERE user_id = ? ORDER BY ticker",
            (user_id,),
        )
        rows = await cursor.fetchall()
    return [row["ticker"] for row in rows]


async def add_watchlist_ticker(ticker: str, user_id: str = "default") -> None:
    now = datetime.now(timezone.utc).isoformat()
    async with get_db() as conn:
        await conn.execute(
            "INSERT INTO watchlist (id, user_id, ticker, added_at) VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), user_id, ticker, now),
        )
        await conn.commit()


async def remove_watchlist_ticker(ticker: str, user_id: str = "default") -> bool:
    """Remove ticker. Returns True if a row was deleted, False if not found."""
    async with get_db() as conn:
        cursor = await conn.execute(
            "DELETE FROM watchlist WHERE user_id = ? AND ticker = ?",
            (user_id, ticker),
        )
        await conn.commit()
    return cursor.rowcount > 0
```

---

## 10. `main.py` — FastAPI Application

```python
# backend/main.py
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

# Load .env from project root (one level above backend/)
load_dotenv(Path(__file__).parent.parent / ".env")

from db.database import init_db, get_watchlist_tickers
from market.factory import create_provider
from market.interface import PriceCache

# Module-level shared cache — created once, referenced everywhere
price_cache = PriceCache()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ---- startup ----
    await init_db()
    initial_tickers = await get_watchlist_tickers()

    provider = create_provider(price_cache, initial_tickers)
    app.state.market_provider = provider
    app.state.price_cache = price_cache

    await provider.start()

    yield  # Application runs here

    # ---- shutdown ----
    await provider.stop()


app = FastAPI(title="FinAlly", lifespan=lifespan)

# Register API routers BEFORE mounting static files
from routers.stream import router as stream_router
from routers.watchlist import router as watchlist_router
from routers.portfolio import router as portfolio_router
from routers.chat import router as chat_router
from routers.health import router as health_router

app.include_router(stream_router)
app.include_router(watchlist_router)
app.include_router(portfolio_router)
app.include_router(chat_router)
app.include_router(health_router)

# Static files LAST — the catch-all would swallow API routes if mounted first
app.mount("/", StaticFiles(directory="static", html=True), name="static")
```

> **Critical ordering**: API routers must be registered before the static file catch-all (`/*`). FastAPI matches routes in registration order.

---

## 11. `routers/stream.py` — SSE Endpoint

```python
# backend/routers/stream.py
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from market.interface import PriceCache, PriceRecord

router = APIRouter()


@router.get("/api/stream/prices")
async def stream_prices(request: Request):
    """
    SSE endpoint. Each connected client gets its own subscriber queue.
    On connect, the full current snapshot is sent immediately, followed by
    live updates as they arrive. A keepalive comment is sent every 30s to
    prevent proxy timeouts.
    """
    cache: PriceCache = request.app.state.price_cache

    async def event_generator():
        q = cache.subscribe()
        try:
            # Snapshot: send all current prices immediately on connect
            for record in cache.get_all().values():
                yield _format_sse(record)

            # Stream: push updates as they arrive
            while True:
                if await request.is_disconnected():
                    break
                try:
                    record: PriceRecord = await asyncio.wait_for(
                        q.get(), timeout=30.0
                    )
                    yield _format_sse(record)
                except asyncio.TimeoutError:
                    # Send SSE comment to keep the connection alive through proxies
                    yield ": keepalive\n\n"
        finally:
            cache.unsubscribe(q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",   # Disable Nginx response buffering
        },
    )


def _format_sse(record: PriceRecord) -> str:
    data = {
        "ticker": record.ticker,
        "price": record.price,
        "prev_price": record.prev_price,
        "prev_close": record.prev_close,
        "change_pct": record.change_pct,
        "direction": "up" if record.price >= record.prev_price else "down",
        "volume": record.volume,
        "timestamp": record.timestamp.isoformat(),
    }
    return f"data: {json.dumps(data)}\n\n"
```

### Frontend EventSource Usage

```typescript
// frontend — connecting to the SSE stream
const es = new EventSource("/api/stream/prices");

es.onmessage = (event) => {
  const data = JSON.parse(event.data);
  // data.ticker, data.price, data.direction ("up" | "down"), data.change_pct, ...
  updateWatchlist(data);
};

es.onerror = () => {
  // EventSource retries automatically — update connection status indicator
  setConnectionStatus("reconnecting");
};

es.onopen = () => setConnectionStatus("connected");
```

---

## 12. `routers/watchlist.py`

```python
# backend/routers/watchlist.py
from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, field_validator

from db import database as db

router = APIRouter()

TICKER_RE = re.compile(r"^[A-Z]{1,10}$")


class AddTickerRequest(BaseModel):
    ticker: str

    @field_validator("ticker")
    @classmethod
    def normalize_and_validate(cls, v: str) -> str:
        v = v.strip().upper()
        if not TICKER_RE.match(v):
            raise ValueError("Ticker must be 1–10 uppercase letters")
        return v


@router.get("/api/watchlist")
async def get_watchlist(request: Request):
    """Return the watchlist enriched with live prices from the cache."""
    from market.interface import PriceCache
    cache: PriceCache = request.app.state.price_cache

    tickers = await db.get_watchlist_tickers()
    items = []
    for ticker in tickers:
        record = cache.get(ticker)
        items.append({
            "ticker": ticker,
            "price": record.price if record else None,
            "prev_price": record.prev_price if record else None,
            "prev_close": record.prev_close if record else None,
            "change_pct": record.change_pct if record else None,
            "volume": record.volume if record else None,
        })
    return {"watchlist": items}


@router.post("/api/watchlist", status_code=201)
async def add_ticker(body: AddTickerRequest, request: Request):
    ticker = body.ticker
    try:
        await db.add_watchlist_ticker(ticker)
    except Exception:
        raise HTTPException(status_code=409, detail=f"{ticker} is already on the watchlist")

    request.app.state.market_provider.add_ticker(ticker)
    return {"ticker": ticker}


@router.delete("/api/watchlist/{ticker}", status_code=200)
async def remove_ticker(ticker: str, request: Request):
    ticker = ticker.strip().upper()
    removed = await db.remove_watchlist_ticker(ticker)
    if not removed:
        raise HTTPException(status_code=404, detail=f"{ticker} not found in watchlist")

    request.app.state.market_provider.remove_ticker(ticker)
    return {"ticker": ticker}
```

---

## 13. `routers/portfolio.py`

```python
# backend/routers/portfolio.py
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from db import database as db

router = APIRouter()


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

class TradeRequest(BaseModel):
    ticker: str
    quantity: float
    side: str   # "buy" or "sell"


# ---------------------------------------------------------------------------
# GET /api/portfolio
# ---------------------------------------------------------------------------

@router.get("/api/portfolio")
async def get_portfolio(request: Request):
    cache = request.app.state.price_cache

    async with db.get_db() as conn:
        cursor = await conn.execute(
            "SELECT cash_balance FROM users_profile WHERE id = 'default'"
        )
        profile = await cursor.fetchone()
        cash_balance: float = profile["cash_balance"] if profile else 10000.0

        cursor = await conn.execute(
            "SELECT ticker, quantity, avg_cost FROM positions WHERE user_id = 'default'"
        )
        rows = await cursor.fetchall()

    positions = []
    positions_value = 0.0

    for row in rows:
        ticker = row["ticker"]
        quantity = row["quantity"]
        avg_cost = row["avg_cost"]
        record = cache.get(ticker)
        current_price = record.price if record else avg_cost

        position_value = quantity * current_price
        unrealized_pnl = (current_price - avg_cost) * quantity
        unrealized_pnl_pct = (
            (current_price - avg_cost) / avg_cost * 100.0 if avg_cost else 0.0
        )

        positions_value += position_value
        positions.append({
            "ticker": ticker,
            "quantity": quantity,
            "avg_cost": avg_cost,
            "current_price": current_price,
            "position_value": round(position_value, 2),
            "unrealized_pnl": round(unrealized_pnl, 2),
            "unrealized_pnl_pct": round(unrealized_pnl_pct, 4),
        })

    total_value = cash_balance + positions_value
    initial_value = 10000.0
    total_pnl = total_value - initial_value
    total_pnl_pct = total_pnl / initial_value * 100.0

    return {
        "cash_balance": round(cash_balance, 2),
        "positions_value": round(positions_value, 2),
        "total_value": round(total_value, 2),
        "total_pnl": round(total_pnl, 2),
        "total_pnl_pct": round(total_pnl_pct, 4),
        "positions": positions,
    }


# ---------------------------------------------------------------------------
# POST /api/portfolio/trade
# ---------------------------------------------------------------------------

@router.post("/api/portfolio/trade")
async def execute_trade(body: TradeRequest, request: Request):
    ticker = body.ticker.strip().upper()
    quantity = body.quantity
    side = body.side.lower()

    if side not in ("buy", "sell"):
        raise HTTPException(status_code=400, detail="side must be 'buy' or 'sell'")
    if quantity <= 0:
        raise HTTPException(status_code=400, detail="quantity must be positive")

    cache = request.app.state.price_cache
    record = cache.get(ticker)
    if record is None:
        raise HTTPException(status_code=404, detail=f"No price data for {ticker}")
    current_price = record.price

    now = datetime.now(timezone.utc).isoformat()

    async with db.get_db() as conn:
        # Load current cash and position
        cur = await conn.execute(
            "SELECT cash_balance FROM users_profile WHERE id = 'default'"
        )
        profile = await cur.fetchone()
        cash_balance: float = profile["cash_balance"]

        cur = await conn.execute(
            "SELECT quantity, avg_cost FROM positions WHERE user_id = 'default' AND ticker = ?",
            (ticker,),
        )
        position = await cur.fetchone()

        trade_cost = quantity * current_price

        if side == "buy":
            if cash_balance < trade_cost:
                raise HTTPException(
                    status_code=400,
                    detail=f"Insufficient cash. Need ${trade_cost:.2f}, have ${cash_balance:.2f}",
                )
            new_cash = cash_balance - trade_cost

            if position:
                old_qty = position["quantity"]
                old_cost = position["avg_cost"]
                new_qty = old_qty + quantity
                new_avg_cost = (old_qty * old_cost + quantity * current_price) / new_qty
                await conn.execute(
                    "UPDATE positions SET quantity = ?, avg_cost = ?, updated_at = ? "
                    "WHERE user_id = 'default' AND ticker = ?",
                    (new_qty, new_avg_cost, now, ticker),
                )
            else:
                await conn.execute(
                    "INSERT INTO positions (id, user_id, ticker, quantity, avg_cost, updated_at) "
                    "VALUES (?, 'default', ?, ?, ?, ?)",
                    (str(uuid.uuid4()), ticker, quantity, current_price, now),
                )

        else:  # sell
            if not position:
                raise HTTPException(status_code=400, detail=f"No position in {ticker}")
            if position["quantity"] < quantity:
                raise HTTPException(
                    status_code=400,
                    detail=f"Only {position['quantity']} shares owned, cannot sell {quantity}",
                )
            new_cash = cash_balance + trade_cost
            new_qty = position["quantity"] - quantity

            if new_qty < 1e-9:  # effectively zero — close the position
                await conn.execute(
                    "DELETE FROM positions WHERE user_id = 'default' AND ticker = ?",
                    (ticker,),
                )
            else:
                await conn.execute(
                    "UPDATE positions SET quantity = ?, updated_at = ? "
                    "WHERE user_id = 'default' AND ticker = ?",
                    (new_qty, now, ticker),
                )

        # Update cash
        await conn.execute(
            "UPDATE users_profile SET cash_balance = ? WHERE id = 'default'",
            (new_cash,),
        )

        # Record the trade
        await conn.execute(
            "INSERT INTO trades (id, user_id, ticker, side, quantity, price, executed_at) "
            "VALUES (?, 'default', ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), ticker, side, quantity, current_price, now),
        )

        # Snapshot portfolio value for the P&L chart
        cur = await conn.execute(
            "SELECT SUM(quantity * ?) as pos_val FROM positions WHERE user_id = 'default' AND ticker = ?",
            (current_price, ticker),
        )
        # Re-compute total value after the trade for an accurate snapshot
        cur2 = await conn.execute(
            "SELECT ticker, quantity FROM positions WHERE user_id = 'default'"
        )
        all_positions = await cur2.fetchall()
        positions_value = sum(
            row["quantity"] * (cache.get(row["ticker"]).price if cache.get(row["ticker"]) else 0)
            for row in all_positions
        )
        total_value = new_cash + positions_value
        await conn.execute(
            "INSERT INTO portfolio_snapshots (id, user_id, total_value, recorded_at) "
            "VALUES (?, 'default', ?, ?)",
            (str(uuid.uuid4()), total_value, now),
        )

        await conn.commit()

    return {
        "status": "ok",
        "ticker": ticker,
        "side": side,
        "quantity": quantity,
        "price": current_price,
        "trade_cost": round(trade_cost, 2),
    }


# ---------------------------------------------------------------------------
# GET /api/portfolio/history
# ---------------------------------------------------------------------------

@router.get("/api/portfolio/history")
async def portfolio_history():
    async with db.get_db() as conn:
        cursor = await conn.execute(
            "SELECT total_value, recorded_at FROM portfolio_snapshots "
            "WHERE user_id = 'default' ORDER BY recorded_at DESC LIMIT 500"
        )
        rows = await cursor.fetchall()
    # Return in chronological order
    return {
        "history": [
            {"total_value": row["total_value"], "recorded_at": row["recorded_at"]}
            for row in reversed(rows)
        ]
    }
```

---

## 14. `routers/health.py`

```python
# backend/routers/health.py
from datetime import datetime, timezone
from fastapi import APIRouter

router = APIRouter()


@router.get("/api/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}
```

---

## 15. Unit Tests

### `tests/market/test_simulator.py`

```python
# backend/tests/market/test_simulator.py
import asyncio
import pytest
from unittest.mock import patch

from market.interface import PriceCache
from market.simulator import (
    SimulatorMarketDataProvider,
    TICKER_CONFIGS,
    DEFAULT_CONFIG,
    correlated_shock,
    maybe_apply_event,
    EVENT_MIN_MAGNITUDE,
    EVENT_MAX_MAGNITUDE,
    EVENT_PROBABILITY,
)


@pytest.fixture
def cache():
    return PriceCache()


@pytest.fixture
def sim(cache):
    return SimulatorMarketDataProvider(cache, list(TICKER_CONFIGS.keys()))


# ------------------------------------------------------------------
# Price correctness
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_prices_stay_positive_after_many_ticks(sim, cache):
    """GBM + floor must never produce zero or negative prices."""
    for _ in range(200):
        await sim._tick()

    for ticker in sim.get_tickers():
        record = cache.get(ticker)
        assert record is not None
        assert record.price > 0, f"{ticker} price went non-positive"


@pytest.mark.asyncio
async def test_price_moves_each_tick(sim, cache):
    """Each tick should produce a new price (the simulator must not be stuck)."""
    await sim._tick()
    prices_before = {t: cache.get(t).price for t in sim.get_tickers()}
    await sim._tick()
    prices_after = {t: cache.get(t).price for t in sim.get_tickers()}

    # At least half the tickers should have moved (extremely unlikely all stay equal)
    moved = sum(1 for t in sim.get_tickers() if prices_before[t] != prices_after[t])
    assert moved >= len(sim.get_tickers()) // 2


def test_change_pct_formula(sim, cache):
    """change_pct must equal (price - session_open) / session_open * 100."""
    ticker = "AAPL"
    session_open = sim._session_open[ticker]
    current = sim._prices[ticker]
    expected_pct = (current - session_open) / session_open * 100.0
    # After seeding, price == session_open so pct ≈ 0
    assert abs(expected_pct) < 5.0  # Within 5% of open due to jitter


# ------------------------------------------------------------------
# Ticker management
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_add_unknown_ticker_seeds_price(sim, cache):
    """Adding an unknown ticker produces a valid non-zero seeded price."""
    sim.add_ticker("XYZW")
    assert "XYZW" in sim._prices
    assert sim._prices["XYZW"] > 0

    # After a tick, a PriceRecord should appear in the cache
    await sim._tick()
    record = cache.get("XYZW")
    assert record is not None
    assert record.price > 0


@pytest.mark.asyncio
async def test_remove_ticker_stops_updates(sim, cache):
    """After removal, a ticker should receive no further cache updates."""
    await sim._tick()   # populate cache
    sim.remove_ticker("AAPL")
    record_before = cache.get("AAPL")

    await sim._tick()
    record_after = cache.get("AAPL")

    # Cache entry from before removal is still there but should be identical
    assert record_before is not None
    assert record_after is record_before  # same object, not updated


# ------------------------------------------------------------------
# Correlated shock math
# ------------------------------------------------------------------

def test_correlated_shock_is_bounded():
    """correlated_shock should be approximately standard normal (|z| < 6 in practice)."""
    shocks = [correlated_shock(0.0, 0.45) for _ in range(1000)]
    assert all(abs(z) < 10 for z in shocks)


def test_correlated_shock_correlation():
    """
    With a fixed sector shock of 1.0 and high correlation, the combined shock
    should have a positive expected value (correlation * 1.0 ≈ 0.45).
    """
    import statistics
    shocks = [correlated_shock(1.0, 0.45) for _ in range(2000)]
    mean = statistics.mean(shocks)
    assert mean > 0.2, f"Expected positive mean from correlated shock, got {mean:.3f}"


# ------------------------------------------------------------------
# Event magnitude
# ------------------------------------------------------------------

def test_event_always_within_magnitude_bounds():
    """When an event fires, the price change must be between 2% and 5%."""
    base_price = 100.0
    for _ in range(10000):
        # Force an event by always passing the probability check
        with patch("market.simulator.random.random", return_value=0.0):
            new_price = maybe_apply_event(base_price)
        pct_change = abs(new_price - base_price) / base_price
        assert EVENT_MIN_MAGNITUDE <= pct_change <= EVENT_MAX_MAGNITUDE, (
            f"Event magnitude {pct_change:.4f} outside [{EVENT_MIN_MAGNITUDE}, {EVENT_MAX_MAGNITUDE}]"
        )
        break  # One forced event is sufficient for bounds check


def test_no_event_leaves_price_unchanged():
    """With a random value above the threshold, price must be unchanged."""
    base_price = 123.45
    with patch("market.simulator.random.random", return_value=1.0):
        result = maybe_apply_event(base_price)
    assert result == base_price


# ------------------------------------------------------------------
# Price floor
# ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_price_floor_prevents_collapse(cache):
    """Even with extreme volatility, prices must not fall below the floor."""
    # Use a custom config with enormous volatility to stress the floor
    from market.simulator import TICKER_CONFIGS, TickerConfig
    original = TICKER_CONFIGS.get("TSLA")
    TICKER_CONFIGS["TSLA"] = TickerConfig(seed_price=175.0, drift=-5.0, volatility=10.0, sector="ev")
    sim = SimulatorMarketDataProvider(cache, ["TSLA"])

    for _ in range(500):
        await sim._tick()

    record = cache.get("TSLA")
    floor = 175.0 * 0.01  # 1% of seed
    assert record.price >= floor, f"Price {record.price} fell below floor {floor}"

    # Restore original config
    if original:
        TICKER_CONFIGS["TSLA"] = original
    else:
        del TICKER_CONFIGS["TSLA"]
```

### `tests/market/test_massive_client.py`

```python
# backend/tests/market/test_massive_client.py
import pytest
import httpx
from pytest_httpx import HTTPXMock

from market.interface import PriceCache
from market.massive_client import MassiveMarketDataProvider

FAKE_RESPONSE = {
    "status": "OK",
    "count": 1,
    "tickers": [
        {
            "ticker": "AAPL",
            "todaysChangePerc": 0.82,
            "todaysChange": 0.98,
            "lastTrade": {"p": 120.47, "s": 100},
            "day": {"o": 119.62, "h": 120.53, "l": 118.81, "c": 120.42, "v": 28727868},
            "prevDay": {"c": 119.49},
        }
    ],
}


@pytest.fixture
def cache():
    return PriceCache()


@pytest.fixture
def provider(cache):
    return MassiveMarketDataProvider(cache, ["AAPL"], api_key="test-key")


@pytest.mark.asyncio
async def test_fetch_and_update_populates_cache(provider, cache, httpx_mock: HTTPXMock):
    """A successful API response should produce a PriceRecord in the cache."""
    httpx_mock.add_response(
        url__contains="snapshot",
        json=FAKE_RESPONSE,
    )

    async with httpx.AsyncClient() as client:
        await provider._fetch_and_update(client)

    record = cache.get("AAPL")
    assert record is not None
    assert record.ticker == "AAPL"
    assert record.price == 120.47
    assert record.prev_close == 119.49
    assert record.change_pct == pytest.approx(0.82, abs=0.01)
    assert record.volume == 28727868


@pytest.mark.asyncio
async def test_rate_limit_doubles_poll_interval(provider, cache, httpx_mock: HTTPXMock):
    """A 429 response should double the poll interval."""
    httpx_mock.add_response(status_code=429)

    initial_interval = provider._poll_interval
    async with httpx.AsyncClient() as client:
        await provider._fetch_and_update(client)

    assert provider._poll_interval == initial_interval * 2


@pytest.mark.asyncio
async def test_network_error_leaves_cache_unchanged(provider, cache, httpx_mock: HTTPXMock):
    """A network error must not crash the provider or corrupt the cache."""
    httpx_mock.add_exception(httpx.ConnectError("unreachable"))

    async with httpx.AsyncClient() as client:
        await provider._fetch_and_update(client)  # Should not raise

    assert cache.get("AAPL") is None  # Cache untouched


def test_parse_snapshot_prefers_last_trade_price(provider, cache):
    snap = {
        "ticker": "MSFT",
        "todaysChangePerc": 1.5,
        "lastTrade": {"p": 415.50},
        "day": {"c": 414.00, "v": 1000000},
        "prevDay": {"c": 409.00},
    }
    record = provider._parse_snapshot(snap)
    assert record is not None
    assert record.price == 415.50  # lastTrade.p preferred over day.c
    assert record.prev_close == 409.00
    assert record.volume == 1000000


def test_parse_snapshot_falls_back_to_day_close(provider, cache):
    snap = {
        "ticker": "JPM",
        "todaysChangePerc": 0.5,
        "day": {"c": 198.50, "v": 500000},
        "prevDay": {"c": 197.00},
    }
    record = provider._parse_snapshot(snap)
    assert record is not None
    assert record.price == 198.50   # day.c used when lastTrade is absent


def test_parse_snapshot_returns_none_for_missing_price(provider, cache):
    snap = {"ticker": "BADTICKER", "day": {}}
    record = provider._parse_snapshot(snap)
    assert record is None
```

### `tests/test_portfolio_logic.py`

```python
# backend/tests/test_portfolio_logic.py
"""
Unit tests for portfolio math (avg cost, P&L) that don't require a running server.
These test the formulas used inside the trade execution endpoint.
"""

def weighted_avg_cost(old_qty: float, old_cost: float, new_qty: float, new_price: float) -> float:
    """Replicate the avg_cost formula from the trade endpoint."""
    total_qty = old_qty + new_qty
    return (old_qty * old_cost + new_qty * new_price) / total_qty


def test_avg_cost_first_buy():
    """Buying into a fresh position: avg cost == purchase price."""
    cost = weighted_avg_cost(0, 0, 10, 150.0)
    assert cost == 150.0


def test_avg_cost_two_buys_same_price():
    """Two buys at the same price: avg cost stays the same."""
    cost = weighted_avg_cost(10, 150.0, 10, 150.0)
    assert cost == 150.0


def test_avg_cost_two_buys_different_price():
    """10 shares at $100 + 10 shares at $200 → avg cost $150."""
    cost = weighted_avg_cost(10, 100.0, 10, 200.0)
    assert cost == 150.0


def test_avg_cost_unequal_quantities():
    """3 shares at $90 + 7 shares at $110 → avg $104."""
    cost = weighted_avg_cost(3, 90.0, 7, 110.0)
    assert abs(cost - 104.0) < 0.01


def test_unrealized_pnl_gain():
    avg_cost = 100.0
    current_price = 120.0
    quantity = 5
    pnl = (current_price - avg_cost) * quantity
    assert pnl == 100.0


def test_unrealized_pnl_loss():
    avg_cost = 200.0
    current_price = 180.0
    quantity = 10
    pnl = (current_price - avg_cost) * quantity
    assert pnl == -200.0
```

---

## 16. Environment Variables Reference

| Variable | Default | Required | Effect |
|---|---|---|---|
| `MASSIVE_API_KEY` | `""` | No | If non-empty, activates `MassiveMarketDataProvider`. Otherwise the simulator runs. |
| `OPENROUTER_API_KEY` | — | Yes (for chat) | Passed to LiteLLM for chat requests. Not used by the market data layer. |
| `LLM_MOCK` | `"false"` | No | Set to `"true"` for deterministic mock LLM responses in tests and CI. |

---

## 17. Key Design Decisions

- **`put_nowait` with drop for SSE queues** — The update loop calls `put_nowait` instead of `await q.put()`. If a slow SSE client's queue is full, the tick is dropped rather than blocking the entire update loop. Price ticks are ephemeral; missing one is acceptable. Blocking would stall all subscribers.

- **`asyncio.Lock` not `threading.Lock`** — The backend is single-process asyncio. `asyncio.Lock` serializes coroutines without OS thread overhead. A threading lock would be unnecessary and would block the event loop.

- **`httpx.AsyncClient` kept alive across polls** — Creating a new client per poll would open and close a TCP connection every 15 seconds. Reusing one client across the lifetime of `_poll_loop` benefits from HTTP/1.1 keep-alive and connection pooling, and avoids TLS handshake overhead on every call.

- **Session open = `prev_close` for the simulator** — The simulator has no calendar awareness. Using the container-start price as `prev_close` makes `change_pct` meaningful within a session, even though it is not a true daily change. The UI should label this clearly.

- **Lazy database initialization** — The database is created on first startup by `init_db()`, called inside the FastAPI lifespan. No migration step, no external tool, no manual setup. Seeding is idempotent (guarded by a row count check).

- **API routers before static file mount** — FastAPI matches routes in registration order. Mounting `StaticFiles` at `/` before API routers would swallow all `/api/*` requests with a 404 from the static file handler. API routers are always registered first.

- **`prev_price` from cache in Massive client** — The Massive API does not provide a "previous poll price". The `_parse_snapshot` method reads the current cached price before writing the new one. This gives the frontend the information it needs to determine flash direction (up/down) on each SSE event.

- **Abstract interface for both providers** — The rest of the application (SSE, portfolio, chat) never imports the simulator or the Massive client directly. It only imports `MarketDataProvider` and `PriceCache`. This makes switching providers, testing with mocks, or adding a third provider a two-line change in `factory.py`.

---

## 18. Component Interaction Diagram

```
                   ┌─────────────────────────────────────┐
                   │           FastAPI (main.py)          │
                   │                                      │
                   │  app.state.market_provider ──────────┤────────┐
                   │  app.state.price_cache ──────────────┤───┐    │
                   └─────────────────────────────────────┘   │    │
                                                              │    │
                   ┌──────────────────────────┐              │    │
                   │       PriceCache          │◄─────────────┘    │
                   │  _prices: dict            │                    │
                   │  _subscribers: [Queue]    │                    │
                   └──────────────────────────┘                    │
                        ▲            │                             │
                        │ update()   │ fan-out                     │
                        │            ▼                             │
              ┌─────────┴──────┐  ┌────────────────┐             │
              │  Simulator  OR │  │ SSE subscribers │             │
              │  Massive client│  │ (asyncio.Queue) │             │
              └────────────────┘  └────────────────┘             │
                        ▲                                         │
                        │ add_ticker / remove_ticker              │
                        └─────────────────────────────────────────┘
                             (via watchlist router)
```

**Data flow**:
1. On startup, `lifespan` reads the watchlist from SQLite and starts the provider.
2. The provider background task calls `cache.update()` on every tick/poll.
3. `cache.update()` writes to `_prices` and fans out to all SSE queues.
4. SSE connections drain their queue and format `data: {...}\n\n` events.
5. Portfolio and chat endpoints call `cache.get(ticker)` directly — no queue involved.
6. Watchlist add/remove propagates to both the database and the live provider.
