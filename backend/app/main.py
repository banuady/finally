"""FastAPI application entry point."""
import logging
import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .market_data import PriceCache, create_market_data_provider
from .routes.stream import router as stream_router, set_price_cache

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Default tickers for the watchlist
DEFAULT_TICKERS = ["AAPL", "GOOGL", "MSFT", "AMZN", "TSLA", "NVDA", "META", "JPM", "V", "NFLX"]

price_cache = PriceCache()
market_provider = create_market_data_provider(price_cache)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Start market data provider on startup, stop on shutdown."""
    set_price_cache(price_cache)
    await market_provider.start(DEFAULT_TICKERS)
    logger.info("Market data provider started")
    yield
    await market_provider.stop()
    logger.info("Market data provider stopped")


app = FastAPI(title="FinAlly API", lifespan=lifespan)
app.include_router(stream_router)


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok"}


# Serve static frontend files (Next.js export) — only in production
static_dir = os.path.join(os.path.dirname(__file__), "..", "static")
if os.path.isdir(static_dir):
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
