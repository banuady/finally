"""Factory for creating the appropriate market data provider."""
import os

from .cache import PriceCache
from .interface import MarketDataProvider
from .massive import MassiveAPIClient
from .simulator import MarketDataSimulator


def create_market_data_provider(cache: PriceCache) -> MarketDataProvider:
    """
    Return a MarketDataProvider based on environment configuration.

    - If MASSIVE_API_KEY is set and non-empty, returns a MassiveAPIClient.
    - Otherwise, returns the built-in MarketDataSimulator.
    """
    massive_api_key = os.getenv("MASSIVE_API_KEY", "").strip()
    if massive_api_key:
        return MassiveAPIClient(api_key=massive_api_key, cache=cache)
    return MarketDataSimulator(cache=cache)
