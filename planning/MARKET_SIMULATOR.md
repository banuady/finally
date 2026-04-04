# Market Simulator

This document covers the design and implementation of the built-in market simulator — the default market data provider when `MASSIVE_API_KEY` is not set. It conforms to the `MarketDataProvider` interface defined in `MARKET_INTERFACE.md`.

---

## Design Goals

- **Visually convincing**: prices move continuously, flash on every update, sparklines fill in naturally
- **Correlated moves**: tech stocks move together; financials cluster separately
- **Dramatic moments**: occasional news-style spikes to make the demo lively
- **Zero dependencies**: pure Python math, no external services
- **Realistic seed prices**: starts near real-world values so positions feel credible

---

## Price Model: Geometric Brownian Motion

GBM is the standard model for continuous stock prices. For each tick:

```
S(t + dt) = S(t) * exp((μ - σ²/2) * dt + σ * √dt * Z)
```

Where:
- `S(t)` — current price
- `μ` — drift (annualized; controls long-term trend direction)
- `σ` — volatility (annualized; controls how much prices swing)
- `dt` — time step (0.5 seconds expressed as a fraction of a trading year)
- `Z` — standard normal random variable `N(0, 1)`

The `dt` for a 0.5-second tick, given ~252 trading days × 6.5 trading hours × 3600 seconds:

```python
SECONDS_PER_TRADING_YEAR = 252 * 6.5 * 3600  # ≈ 5,896,800
UPDATE_INTERVAL = 0.5  # seconds
DT = UPDATE_INTERVAL / SECONDS_PER_TRADING_YEAR  # ≈ 8.48e-8
```

At this scale, `σ * √dt` for a stock with 30% annualized volatility ≈ `0.30 * 0.000291` ≈ **0.0087%** per tick — realistic small moves, occasionally compounding into larger ones.

---

## Seed Prices & Per-Ticker Parameters

Each ticker has its own drift, volatility, and starting price. Correlated tickers share a sector-level random shock.

```python
from dataclasses import dataclass

@dataclass
class TickerConfig:
    seed_price: float   # Starting price (near real-world values as of project creation)
    drift: float        # Annualized drift (0.05 = 5%/year upward bias)
    volatility: float   # Annualized volatility (0.30 = 30%/year)
    sector: str         # Used for correlation grouping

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

# Sector correlation strength (0 = independent, 1 = perfectly correlated)
SECTOR_CORRELATION = 0.45
```

For any ticker not in `TICKER_CONFIGS` (added dynamically by the user or AI), use defaults:

```python
DEFAULT_CONFIG = TickerConfig(seed_price=100.0, drift=0.07, volatility=0.30, sector="unknown")
```

---

## Correlated Random Shocks

Correlation is implemented by mixing a sector-wide shock with a ticker-specific shock:

```python
import numpy as np

def correlated_shock(sector_shock: float, individual_sigma: float, correlation: float) -> float:
    """
    Returns a combined shock with the given correlation to the sector shock.
    Both inputs are standard normal (mean=0, std=1).
    """
    individual_shock = np.random.standard_normal()
    return (correlation * sector_shock +
            np.sqrt(1 - correlation ** 2) * individual_shock)
```

Per update cycle, one shock is generated per sector, then each ticker within that sector blends it with its own independent noise.

---

## Occasional Price Events (Drama)

Every tick, each ticker has a small probability of experiencing a sudden jump — simulating news, earnings surprises, or broad market shocks:

```python
import random

EVENT_PROBABILITY = 0.002   # 0.2% per tick ≈ once every ~83 seconds per ticker
EVENT_MIN_MAGNITUDE = 0.02  # minimum 2% jump
EVENT_MAX_MAGNITUDE = 0.05  # maximum 5% jump

def maybe_apply_event(price: float) -> float:
    if random.random() < EVENT_PROBABILITY:
        direction = random.choice([-1, 1])
        magnitude = random.uniform(EVENT_MIN_MAGNITUDE, EVENT_MAX_MAGNITUDE)
        return price * (1 + direction * magnitude)
    return price
```

---

## Full Simulator Implementation

```python
import asyncio
import math
import random
from datetime import datetime, timezone

import numpy as np

from .market_interface import MarketDataProvider, PriceCache, PriceRecord


class SimulatorMarketDataProvider(MarketDataProvider):
    """
    GBM-based stock price simulator. Produces a PriceRecord for each tracked
    ticker every UPDATE_INTERVAL seconds, pushing updates to the shared cache.
    """

    UPDATE_INTERVAL = 0.5  # seconds between price ticks
    SECONDS_PER_TRADING_YEAR = 252 * 6.5 * 3600
    DT = UPDATE_INTERVAL / SECONDS_PER_TRADING_YEAR

    def __init__(self, cache: PriceCache, initial_tickers: list[str]):
        super().__init__(cache)
        self._tickers: set[str] = set(t.upper() for t in initial_tickers)
        self._task: asyncio.Task | None = None

        # Current simulated prices — keyed by ticker
        self._prices: dict[str, float] = {}
        # Opening price for the session (used for daily change %)
        self._session_open: dict[str, float] = {}

        self._initialize_prices()

    def _initialize_prices(self) -> None:
        for ticker in self._tickers:
            self._seed_ticker(ticker)

    def _seed_ticker(self, ticker: str) -> None:
        if ticker not in self._prices:
            cfg = TICKER_CONFIGS.get(ticker, DEFAULT_CONFIG)
            # Small random offset from seed (±2%) so not all sessions start identically
            jitter = 1 + random.uniform(-0.02, 0.02)
            price = cfg.seed_price * jitter
            self._prices[ticker] = price
            self._session_open[ticker] = price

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
        ticker = ticker.upper()
        self._tickers.add(ticker)
        self._seed_ticker(ticker)

    def remove_ticker(self, ticker: str) -> None:
        self._tickers.discard(ticker.upper())

    def get_tickers(self) -> list[str]:
        return sorted(self._tickers)

    async def _simulate_loop(self) -> None:
        while True:
            await self._tick()
            await asyncio.sleep(self.UPDATE_INTERVAL)

    async def _tick(self) -> None:
        now = datetime.now(timezone.utc)

        # Generate one sector shock per sector this cycle
        sectors = {TICKER_CONFIGS.get(t, DEFAULT_CONFIG).sector for t in self._tickers}
        sector_shocks: dict[str, float] = {
            sector: float(np.random.standard_normal()) for sector in sectors
        }

        for ticker in list(self._tickers):
            cfg = TICKER_CONFIGS.get(ticker, DEFAULT_CONFIG)
            current = self._prices.get(ticker)
            if current is None:
                self._seed_ticker(ticker)
                current = self._prices[ticker]

            # GBM step
            sector_shock = sector_shocks.get(cfg.sector, 0.0)
            z = correlated_shock(sector_shock, cfg.volatility, SECTOR_CORRELATION)
            drift_term = (cfg.drift - 0.5 * cfg.volatility ** 2) * self.DT
            diffusion_term = cfg.volatility * math.sqrt(self.DT) * z
            new_price = current * math.exp(drift_term + diffusion_term)

            # Occasional dramatic event
            new_price = maybe_apply_event(new_price)

            # Floor at 1% of seed price (prevent going negative or absurdly small)
            floor = TICKER_CONFIGS.get(ticker, DEFAULT_CONFIG).seed_price * 0.01
            new_price = max(new_price, floor)

            # Round to 2 decimal places (cents)
            new_price = round(new_price, 2)

            session_open = self._session_open.get(ticker, new_price)
            change_pct = (new_price - session_open) / session_open * 100

            record = PriceRecord(
                ticker=ticker,
                price=new_price,
                prev_price=current,
                prev_close=session_open,   # session open acts as "previous close"
                change_pct=round(change_pct, 4),
                timestamp=now,
                volume=0.0,  # simulator does not track volume
            )

            self._prices[ticker] = new_price
            await self._cache.update(record)
```

---

## Session Reset

The simulator uses the session start price as `prev_close` (equivalent to daily open). This means `change_pct` is the change since the container started — not a true daily change. This is clearly visible in the UI and acceptable for a simulated demo environment. A note in the UI tooltips can explain this.

If a true daily-reset is desired, a background task can snapshot `self._prices` at a wall-clock market open time (9:30 AM ET) and use those as the day's open prices.

---

## Adding Unknown Tickers

When the user (or the AI) adds a ticker that isn't in `TICKER_CONFIGS`, the simulator seeds it with `DEFAULT_CONFIG` (seed price $100, 30% vol, 7% drift). The price will move realistically, but from an arbitrary baseline. The UI should not show daily change % for unknown tickers until a session open baseline is established.

---

## Testing the Simulator

Key properties to verify in unit tests:

```python
def test_price_stays_positive():
    """GBM with floor should never produce zero or negative prices."""
    ...

def test_price_moves_each_tick():
    """Every tick should produce a different price (not stuck)."""
    ...

def test_change_pct_correct():
    """change_pct should equal (price - session_open) / session_open * 100."""
    ...

def test_add_ticker_seeds_price():
    """add_ticker on an unknown ticker should seed a valid starting price."""
    ...

def test_correlated_moves():
    """Tech stocks should have positive price correlation over many ticks."""
    # Statistical test: generate N ticks, check Pearson correlation > 0.2
    ...

def test_event_magnitude():
    """When an event fires, price jump should be between 2% and 5%."""
    ...
```

---

## Summary of Parameters

| Parameter            | Value        | Rationale                                          |
|----------------------|--------------|----------------------------------------------------|
| `UPDATE_INTERVAL`    | 0.5 seconds  | Matches PLAN.md spec; fast enough to look live     |
| `SECTOR_CORRELATION` | 0.45         | Moderate — noticeable co-movement without lockstep |
| `EVENT_PROBABILITY`  | 0.2% / tick  | ≈ once per 83 seconds per ticker; occasional drama |
| `EVENT_MAGNITUDE`    | 2–5%         | Noticeable but not catastrophic                    |
| Default volatility   | 30%/year     | Mid-range for unknown tickers                      |
| Price floor          | 1% of seed   | Prevents simulation collapse on high-vol tickers   |
