"""
Binance Public API wrapper — no keys required.
Handles rate limiting, retries, and weight tracking.
"""

import asyncio
import logging
import time
from typing import Optional
import aiohttp

logger = logging.getLogger(__name__)

BASE_URL = "https://api.binance.com"

# Weight costs per endpoint
WEIGHT_ALL_TICKERS = 40
WEIGHT_KLINES = 2
WEIGHT_ORDERBOOK = 5
WEIGHT_PRICE = 2

WEIGHT_LIMIT_PER_MINUTE = 1200
SAFE_WEIGHT_LIMIT = 800  # Use only 67% of limit for headroom


class RateLimiter:
    """Tracks API weight usage within a rolling 1-minute window."""

    def __init__(self):
        self._window_start = time.monotonic()
        self._weight_used = 0

    def _reset_if_new_window(self):
        now = time.monotonic()
        if now - self._window_start >= 60:
            self._window_start = now
            self._weight_used = 0

    async def consume(self, weight: int):
        """Wait if consuming this weight would exceed the safe limit."""
        self._reset_if_new_window()
        while self._weight_used + weight > SAFE_WEIGHT_LIMIT:
            wait = 60 - (time.monotonic() - self._window_start) + 0.1
            logger.debug(f"Rate limit headroom reached, waiting {wait:.1f}s")
            await asyncio.sleep(max(wait, 0.1))
            self._reset_if_new_window()
        self._weight_used += weight

    @property
    def weight_used(self) -> int:
        self._reset_if_new_window()
        return self._weight_used

    @property
    def weight_remaining(self) -> int:
        return SAFE_WEIGHT_LIMIT - self.weight_used


class BinancePublic:
    """Async Binance public API client."""

    def __init__(self):
        self._session: Optional[aiohttp.ClientSession] = None
        self._rate_limiter = RateLimiter()
        self._ip_banned = False

    async def __aenter__(self):
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            headers={"User-Agent": "VaultRadar/3.0"},
        )
        return self

    async def __aexit__(self, *args):
        if self._session:
            await self._session.close()

    async def _get(self, path: str, params: dict, weight: int) -> dict | list:
        """Core GET with rate limiting, retries, and error handling."""
        if self._ip_banned:
            raise RuntimeError("IP banned by Binance (418). Restart the app and wait.")

        await self._rate_limiter.consume(weight)

        url = f"{BASE_URL}{path}"
        backoff = 1.0

        for attempt in range(5):
            try:
                async with self._session.get(url, params=params) as resp:
                    if resp.status == 200:
                        return await resp.json()

                    if resp.status == 429:
                        retry_after = float(resp.headers.get("Retry-After", backoff * 2))
                        logger.warning(f"Rate limit hit (429). Waiting {retry_after:.1f}s")
                        await asyncio.sleep(retry_after)
                        backoff = min(backoff * 2, 30)
                        continue

                    if resp.status == 418:
                        self._ip_banned = True
                        logger.error("IP BANNED by Binance (418). All API calls stopped.")
                        raise RuntimeError("IP banned by Binance (418). Wait 2+ minutes before restarting.")

                    body = await resp.text()
                    logger.error(f"Binance API error {resp.status}: {body[:200]}")
                    if resp.status >= 500:
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, 30)
                        continue
                    raise ValueError(f"Binance API error {resp.status}: {body[:200]}")

            except aiohttp.ClientError as e:
                if attempt == 4:
                    raise
                logger.warning(f"Connection error (attempt {attempt + 1}): {e}")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

        raise RuntimeError(f"Failed to fetch {path} after 5 attempts")

    async def get_all_tickers(self) -> list[dict]:
        """
        GET /api/v3/ticker/24hr — one call covers all pairs.
        Weight: 40. Returns price, volume, price_change_pct for every pair.
        """
        data = await self._get("/api/v3/ticker/24hr", {}, WEIGHT_ALL_TICKERS)
        return data

    async def get_klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 200,
    ) -> list[dict]:
        """
        GET /api/v3/klines — OHLCV candle data.
        Intervals: 5m, 15m, 1h, 4h, 1d
        Returns list of dicts with keys: open_time, open, high, low, close, volume
        """
        raw = await self._get(
            "/api/v3/klines",
            {"symbol": symbol, "interval": interval, "limit": limit},
            WEIGHT_KLINES,
        )
        return [
            {
                "open_time": int(c[0]),
                "open": float(c[1]),
                "high": float(c[2]),
                "low": float(c[3]),
                "close": float(c[4]),
                "volume": float(c[5]),
                "close_time": int(c[6]),
                "quote_volume": float(c[7]),
                "trades": int(c[8]),
            }
            for c in raw
        ]

    async def get_orderbook(self, symbol: str, limit: int = 20) -> dict:
        """
        GET /api/v3/depth — bid/ask spread and liquidity.
        Weight: 5.
        """
        data = await self._get(
            "/api/v3/depth",
            {"symbol": symbol, "limit": limit},
            WEIGHT_ORDERBOOK,
        )
        return {
            "bids": [[float(p), float(q)] for p, q in data["bids"]],
            "asks": [[float(p), float(q)] for p, q in data["asks"]],
            "spread_pct": (
                (float(data["asks"][0][0]) - float(data["bids"][0][0]))
                / float(data["bids"][0][0])
                * 100
                if data["bids"] and data["asks"]
                else 0
            ),
        }

    async def get_klines_batch(
        self,
        symbols: list[str],
        interval: str,
        limit: int = 200,
        concurrency: int = 20,
    ) -> dict[str, list[dict]]:
        """
        Fetch klines for multiple symbols concurrently.
        Respects rate limits via semaphore.
        """
        sem = asyncio.Semaphore(concurrency)
        results = {}

        async def fetch_one(symbol: str):
            async with sem:
                try:
                    klines = await self.get_klines(symbol, interval, limit)
                    results[symbol] = klines
                except Exception as e:
                    logger.warning(f"Failed to fetch klines for {symbol}: {e}")
                    results[symbol] = []

        await asyncio.gather(*[fetch_one(s) for s in symbols])
        return results

    @property
    def weight_used(self) -> int:
        return self._rate_limiter.weight_used

    @property
    def weight_remaining(self) -> int:
        return self._rate_limiter.weight_remaining

    @property
    def is_banned(self) -> bool:
        return self._ip_banned
