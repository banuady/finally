"""Tests for the market data provider factory."""
import os
import pytest
from app.market_data.cache import PriceCache
from app.market_data.factory import create_market_data_provider
from app.market_data.simulator import MarketDataSimulator
from app.market_data.massive import MassiveAPIClient


def test_factory_returns_simulator_without_api_key(monkeypatch):
    monkeypatch.delenv("MASSIVE_API_KEY", raising=False)
    cache = PriceCache()
    provider = create_market_data_provider(cache)
    assert isinstance(provider, MarketDataSimulator)


def test_factory_returns_simulator_when_key_empty(monkeypatch):
    monkeypatch.setenv("MASSIVE_API_KEY", "")
    cache = PriceCache()
    provider = create_market_data_provider(cache)
    assert isinstance(provider, MarketDataSimulator)


def test_factory_returns_simulator_when_key_whitespace(monkeypatch):
    monkeypatch.setenv("MASSIVE_API_KEY", "   ")
    cache = PriceCache()
    provider = create_market_data_provider(cache)
    assert isinstance(provider, MarketDataSimulator)


def test_factory_returns_massive_client_when_key_provided(monkeypatch):
    monkeypatch.setenv("MASSIVE_API_KEY", "test_api_key_12345")
    cache = PriceCache()
    provider = create_market_data_provider(cache)
    assert isinstance(provider, MassiveAPIClient)
