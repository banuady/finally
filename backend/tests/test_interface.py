"""Tests for the PriceUpdate dataclass."""
from datetime import datetime, timezone
import pytest
from app.market_data.interface import PriceUpdate


def _now() -> datetime:
    return datetime.now(timezone.utc)


def test_price_update_direction_up():
    u = PriceUpdate(ticker="AAPL", price=101.0, previous_price=100.0, timestamp=_now())
    assert u.direction == "up"
    assert u.change == pytest.approx(1.0)
    assert u.change_pct == pytest.approx(1.0)


def test_price_update_direction_down():
    u = PriceUpdate(ticker="AAPL", price=99.0, previous_price=100.0, timestamp=_now())
    assert u.direction == "down"
    assert u.change == pytest.approx(-1.0)
    assert u.change_pct == pytest.approx(-1.0)


def test_price_update_direction_flat():
    u = PriceUpdate(ticker="AAPL", price=100.0, previous_price=100.0, timestamp=_now())
    assert u.direction == "flat"
    assert u.change == pytest.approx(0.0)
    assert u.change_pct == pytest.approx(0.0)


def test_price_update_zero_previous_price():
    u = PriceUpdate(ticker="NEW", price=10.0, previous_price=0.0, timestamp=_now())
    assert u.change_pct == pytest.approx(0.0)


def test_price_update_to_dict():
    ts = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    u = PriceUpdate(ticker="MSFT", price=415.25, previous_price=414.00, timestamp=ts)
    d = u.to_dict()
    assert d["ticker"] == "MSFT"
    assert d["price"] == 415.25
    assert d["previous_price"] == 414.0
    assert d["direction"] == "up"
    assert "timestamp" in d
    assert "change" in d
    assert "change_pct" in d
