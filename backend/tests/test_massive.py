"""Tests for the Massive API client."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import httpx

from app.market_data.cache import PriceCache
from app.market_data.massive import MassiveAPIClient


SAMPLE_SNAPSHOT = {
    "ticker": "AAPL",
    "lastTrade": {"p": 190.5},
    "day": {"c": 190.5, "o": 188.0, "h": 192.0, "l": 187.5},
    "prevDay": {"c": 188.0},
}

SAMPLE_SNAPSHOT_NO_LAST_TRADE = {
    "ticker": "MSFT",
    "lastTrade": {},
    "day": {"c": 415.0},
    "prevDay": {"c": 412.0},
}


def make_client(cache: PriceCache | None = None) -> MassiveAPIClient:
    if cache is None:
        cache = PriceCache()
    return MassiveAPIClient(
        api_key="test_key",
        cache=cache,
        poll_interval=60.0,
        base_url="https://api.polygon.io",
    )


def test_parse_snapshot_basic():
    client = make_client()
    update = client._parse_snapshot(SAMPLE_SNAPSHOT)
    assert update is not None
    assert update.ticker == "AAPL"
    assert update.price == 190.5
    # Previous price comes from prevDay.c since no prior cache entry
    assert update.previous_price == 188.0


def test_parse_snapshot_fallback_to_day_close():
    client = make_client()
    update = client._parse_snapshot(SAMPLE_SNAPSHOT_NO_LAST_TRADE)
    assert update is not None
    assert update.ticker == "MSFT"
    assert update.price == 415.0


def test_parse_snapshot_uses_cached_previous_price():
    client = make_client()
    client._previous_prices["AAPL"] = 189.0
    update = client._parse_snapshot(SAMPLE_SNAPSHOT)
    assert update is not None
    assert update.previous_price == 189.0


def test_parse_snapshot_missing_price_returns_none():
    client = make_client()
    bad = {"ticker": "BAD", "lastTrade": {}, "day": {}, "prevDay": {}}
    assert client._parse_snapshot(bad) is None


def test_parse_snapshot_missing_ticker_returns_none():
    client = make_client()
    assert client._parse_snapshot({}) is None


def test_parse_snapshot_invalid_data_returns_none():
    client = make_client()
    assert client._parse_snapshot({"ticker": "ERR", "lastTrade": {"p": "not_a_number"}, "day": {}, "prevDay": {}}) is None


@pytest.mark.asyncio
async def test_add_and_remove_ticker():
    client = make_client()
    await client.add_ticker("TSLA")
    assert "TSLA" in client._tickers
    await client.remove_ticker("TSLA")
    assert "TSLA" not in client._tickers


@pytest.mark.asyncio
async def test_remove_nonexistent_ticker_no_error():
    client = make_client()
    await client.remove_ticker("NONEXISTENT")  # Should not raise


@pytest.mark.asyncio
async def test_fetch_snapshots_returns_empty_when_no_tickers():
    client = make_client()
    # No client initialized yet
    result = await client._fetch_snapshots([])
    assert result == []


@pytest.mark.asyncio
async def test_fetch_snapshots_http_error():
    cache = PriceCache()
    client = make_client(cache)

    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.text = "Forbidden"

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(
        side_effect=httpx.HTTPStatusError("Forbidden", request=MagicMock(), response=mock_response)
    )
    client._client = mock_client

    result = await client._fetch_snapshots(["AAPL"])
    assert result == []


@pytest.mark.asyncio
async def test_fetch_snapshots_request_error():
    cache = PriceCache()
    client = make_client(cache)

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(side_effect=httpx.RequestError("Network error"))
    client._client = mock_client

    result = await client._fetch_snapshots(["AAPL"])
    assert result == []


@pytest.mark.asyncio
async def test_poll_updates_cache():
    cache = PriceCache()
    client = make_client(cache)
    client._tickers = {"AAPL"}

    mock_client = AsyncMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(return_value={"tickers": [SAMPLE_SNAPSHOT]})
    mock_client.get = AsyncMock(return_value=mock_response)
    client._client = mock_client

    await client._poll()
    update = cache.get("AAPL")
    assert update is not None
    assert update.price == 190.5


@pytest.mark.asyncio
async def test_stop_before_start_no_error():
    client = make_client()
    await client.stop()  # Should not raise


@pytest.mark.asyncio
async def test_get_price_returns_none_before_data():
    cache = PriceCache()
    client = make_client(cache)
    assert client.get_price("AAPL") is None


@pytest.mark.asyncio
async def test_get_latest_prices_empty():
    cache = PriceCache()
    client = make_client(cache)
    assert client.get_latest_prices() == {}
