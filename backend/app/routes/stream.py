"""SSE streaming endpoint for live price updates."""
import asyncio
import json
import logging
from typing import AsyncGenerator

from fastapi import APIRouter
from sse_starlette.sse import EventSourceResponse

from ..market_data import PriceCache

logger = logging.getLogger(__name__)
router = APIRouter()

# Module-level cache reference (set by app startup)
_price_cache: PriceCache | None = None


def set_price_cache(cache: PriceCache) -> None:
    global _price_cache
    _price_cache = cache


async def _price_event_generator(cache: PriceCache) -> AsyncGenerator[dict, None]:
    """Generate SSE events from the price cache subscriber queue."""
    queue = cache.subscribe()
    try:
        while True:
            try:
                update = await asyncio.wait_for(queue.get(), timeout=30.0)
                yield {
                    "event": "price",
                    "data": json.dumps(update.to_dict()),
                }
            except asyncio.TimeoutError:
                # Send a heartbeat comment to keep the connection alive
                yield {"event": "heartbeat", "data": ""}
    except asyncio.CancelledError:
        pass
    finally:
        cache.unsubscribe(queue)


@router.get("/api/stream/prices")
async def stream_prices() -> EventSourceResponse:
    """SSE endpoint — streams live price updates for all watched tickers."""
    if _price_cache is None:
        raise RuntimeError("Price cache not initialized")

    return EventSourceResponse(
        _price_event_generator(_price_cache),
        media_type="text/event-stream",
    )
