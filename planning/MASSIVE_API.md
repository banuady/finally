# Massive API Reference (formerly Polygon.io)

Massive rebranded from Polygon.io on October 30, 2025. The API paths, authentication, and data structures are fully backward-compatible. Code written against `api.polygon.io` works unchanged against `api.massive.com`.

## Base URL & Authentication

```
Base URL:   https://api.massive.com
Legacy URL: https://api.polygon.io  (still works, redirects)
```

Authentication uses a Bearer token in the `Authorization` header:

```http
Authorization: Bearer YOUR_MASSIVE_API_KEY
```

API keys are obtained from the Massive dashboard at `massive.com/dashboard/api-keys`.

---

## Rate Limits & Tiers

| Tier       | REST calls    | WebSocket | Data delay    |
|------------|---------------|-----------|---------------|
| Free       | ~5 calls/min  | No        | 15 min delay  |
| Starter+   | Unlimited     | Yes       | Real-time     |

**Important**: The free tier only provides **15-minute delayed** data. For real-time data via REST polling, a paid plan is required. For FinAlly, the simulator is the recommended default; the Massive client is opt-in for users with a paid API key.

---

## Endpoint 1 — Multi-Ticker Snapshot (Primary)

**This is the main endpoint for FinAlly.** One call returns current price data for all watched tickers simultaneously.

```
GET /v2/snapshot/locale/us/markets/stocks/tickers
```

**Query Parameters:**

| Parameter   | Type    | Required | Description                                                   |
|-------------|---------|----------|---------------------------------------------------------------|
| `tickers`   | string  | No       | Comma-separated list: `AAPL,TSLA,GOOGL`. Omit for all tickers. |
| `include_otc` | boolean | No    | Include OTC securities. Default: `false`                      |

**Example Request:**

```python
import httpx

async def fetch_snapshots(api_key: str, tickers: list[str]) -> dict:
    url = "https://api.massive.com/v2/snapshot/locale/us/markets/stocks/tickers"
    params = {"tickers": ",".join(tickers)}
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient() as client:
        resp = await client.get(url, params=params, headers=headers)
        resp.raise_for_status()
        return resp.json()
```

**Example Response:**

```json
{
  "count": 2,
  "status": "OK",
  "tickers": [
    {
      "ticker": "AAPL",
      "todaysChange": 0.98,
      "todaysChangePerc": 0.82,
      "updated": 1605195918306274000,
      "day": {
        "o": 119.62,
        "h": 120.53,
        "l": 118.81,
        "c": 120.42,
        "v": 28727868,
        "vw": 119.725,
        "dv": "28727868.0"
      },
      "lastTrade": {
        "p": 120.47,
        "s": 236,
        "t": 1605195918306274000,
        "x": 10,
        "c": [14, 41]
      },
      "lastQuote": {
        "P": 120.47,
        "p": 120.46,
        "S": 4,
        "s": 8,
        "t": 1605195918507251700
      },
      "min": {
        "o": 120.435,
        "h": 120.468,
        "l": 120.37,
        "c": 120.42,
        "v": 270796,
        "vw": 120.4129,
        "av": 28724441,
        "t": 1684428720000,
        "n": 762
      },
      "prevDay": {
        "o": 117.19,
        "h": 119.63,
        "l": 116.44,
        "c": 119.49,
        "v": 110597265,
        "vw": 118.4998
      }
    }
  ]
}
```

**Key Fields:**

| Field                | Description                                |
|----------------------|--------------------------------------------|
| `lastTrade.p`        | Most recent trade price — **use this as current price** |
| `day.o`              | Today's open price                         |
| `day.c`              | Day's close/current price                  |
| `day.v`              | Today's total volume                       |
| `todaysChangePerc`   | % change from previous close               |
| `todaysChange`       | Absolute change from previous close        |
| `prevDay.c`          | Previous day's closing price               |
| `updated`            | Nanosecond timestamp of last update        |
| `min.*`              | Last completed 1-minute bar                |

**Extracting current price** (prefer `lastTrade.p`; fall back to `day.c`):

```python
def extract_price(ticker_snapshot: dict) -> float:
    last_trade = ticker_snapshot.get("lastTrade", {})
    if price := last_trade.get("p"):
        return price
    return ticker_snapshot["day"]["c"]

def extract_change_pct(ticker_snapshot: dict) -> float:
    return ticker_snapshot.get("todaysChangePerc", 0.0)
```

---

## Endpoint 2 — Single Ticker Snapshot

```
GET /v2/snapshot/locale/us/markets/stocks/tickers/{ticker}
```

Same response structure as the multi-ticker endpoint but for a single ticker. Use the multi-ticker endpoint for efficiency.

---

## Endpoint 3 — Previous Day Close

Used to seed the "daily open" for calculating change % on the first poll.

```
GET /v2/aggs/ticker/{ticker}/prev
```

**Query Parameters:**

| Parameter  | Type    | Description                              |
|------------|---------|------------------------------------------|
| `adjusted` | boolean | Adjust for splits. Default: `true`       |

**Example Request:**

```python
async def fetch_prev_close(api_key: str, ticker: str) -> dict:
    url = f"https://api.massive.com/v2/aggs/ticker/{ticker}/prev"
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient() as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        if data["results"]:
            return data["results"][0]
        return {}
```

**Example Response:**

```json
{
  "adjusted": true,
  "ticker": "AAPL",
  "queryCount": 1,
  "resultsCount": 1,
  "status": "OK",
  "results": [
    {
      "T": "AAPL",
      "o": 115.55,
      "h": 117.59,
      "l": 114.13,
      "c": 115.97,
      "v": 131704427,
      "vw": 116.3058,
      "t": 1605042000000
    }
  ]
}
```

**Fields**: `T`=ticker, `o/h/l/c`=OHLC, `v`=volume, `vw`=VWAP, `t`=Unix ms timestamp

---

## Endpoint 4 — Historical Aggregate Bars

For populating the main chart with price history.

```
GET /v2/aggs/ticker/{ticker}/range/{multiplier}/{timespan}/{from}/{to}
```

**Example**: Get 1-minute bars for AAPL for the past day:

```
GET /v2/aggs/ticker/AAPL/range/1/minute/2024-01-15/2024-01-15
```

**Timespans**: `second`, `minute`, `hour`, `day`, `week`, `month`, `quarter`, `year`

**Example Response:**

```json
{
  "ticker": "AAPL",
  "adjusted": true,
  "queryCount": 390,
  "resultsCount": 390,
  "status": "OK",
  "results": [
    {
      "o": 74.06,
      "h": 75.15,
      "l": 73.80,
      "c": 75.09,
      "v": 135647456,
      "vw": 74.61,
      "t": 1577941200000,
      "n": 1
    }
  ]
}
```

**Note**: Results are paginated. If more data exists, a `next_url` field is included in the response.

---

## Error Handling

The API returns standard HTTP status codes. Error responses include a `status` and `error` field:

```json
{
  "status": "ERROR",
  "error": "Ticker not found."
}
```

| Status Code | Meaning                                      |
|-------------|----------------------------------------------|
| 200         | Success                                      |
| 400         | Bad request (invalid params)                 |
| 403         | Unauthorized (bad API key)                   |
| 404         | Ticker not found                             |
| 429         | Rate limit exceeded                          |

```python
async def safe_fetch(api_key: str, tickers: list[str]) -> list[dict]:
    try:
        data = await fetch_snapshots(api_key, tickers)
        if data.get("status") == "OK":
            return data.get("tickers", [])
        return []
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:
            # Rate limited — back off and retry
            raise
        return []
    except httpx.RequestError:
        # Network error — return empty, caller handles gracefully
        return []
```

---

## Polling Strategy for FinAlly

The multi-ticker snapshot endpoint returns all data in a single call, making it ideal for polling:

```python
# Recommended polling loop (simplified)
async def polling_loop(api_key: str, get_tickers_fn, cache: PriceCache, interval: float = 15.0):
    while True:
        tickers = get_tickers_fn()
        if tickers:
            snapshots = await fetch_snapshots(api_key, tickers)
            for snap in snapshots.get("tickers", []):
                price = extract_price(snap)
                prev = snap.get("prevDay", {}).get("c", price)
                cache.update(snap["ticker"], price, prev)
        await asyncio.sleep(interval)
```

**Recommended intervals:**
- Free tier (15-min delayed): poll every 60 seconds (data staleness masks polling frequency)
- Paid tier (real-time): poll every 5–15 seconds

---

## Python Package

The official client package has been updated to default to `api.massive.com`:

```bash
pip install polygon-api-client  # updated Oct 2025 for Massive rebrand
```

However, for FinAlly we use direct `httpx` calls (async HTTP) rather than the client library to avoid an extra dependency and maintain full control over the request/response cycle.
