"""Abstract interface for market data providers."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class PriceUpdate:
    """Represents a single price update for a ticker."""
    ticker: str
    price: float
    previous_price: float
    timestamp: datetime
    change: float = field(init=False)
    change_pct: float = field(init=False)
    direction: str = field(init=False)  # "up", "down", or "flat"

    def __post_init__(self) -> None:
        self.change = self.price - self.previous_price
        if self.previous_price != 0:
            self.change_pct = (self.change / self.previous_price) * 100
        else:
            self.change_pct = 0.0
        if self.price > self.previous_price:
            self.direction = "up"
        elif self.price < self.previous_price:
            self.direction = "down"
        else:
            self.direction = "flat"

    def to_dict(self) -> dict:
        return {
            "ticker": self.ticker,
            "price": round(self.price, 4),
            "previous_price": round(self.previous_price, 4),
            "change": round(self.change, 4),
            "change_pct": round(self.change_pct, 4),
            "direction": self.direction,
            "timestamp": self.timestamp.isoformat(),
        }


class MarketDataProvider(ABC):
    """Abstract base class for market data providers."""

    @abstractmethod
    async def start(self, tickers: list[str]) -> None:
        """Start the provider and begin fetching/simulating data for the given tickers."""
        ...

    @abstractmethod
    async def stop(self) -> None:
        """Stop the provider and clean up resources."""
        ...

    @abstractmethod
    async def add_ticker(self, ticker: str) -> None:
        """Add a ticker to track."""
        ...

    @abstractmethod
    async def remove_ticker(self, ticker: str) -> None:
        """Remove a ticker from tracking."""
        ...

    @abstractmethod
    def get_latest_prices(self) -> dict[str, PriceUpdate]:
        """Return the latest price update for all tracked tickers."""
        ...

    @abstractmethod
    def get_price(self, ticker: str) -> Optional[PriceUpdate]:
        """Return the latest price update for a specific ticker."""
        ...
