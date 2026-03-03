"""
SQLite cache for kline data and volume averages.
Reduces API calls — candles older than cache_ttl are re-fetched.
"""

import asyncio
import json
import logging
import time
from typing import Optional

import aiosqlite

logger = logging.getLogger(__name__)

DB_PATH = "vault_radar_cache.db"

# How long cached klines remain valid (seconds)
KLINE_TTL = {
    "5m": 60,
    "15m": 180,
    "1h": 600,
    "4h": 1800,
    "1d": 3600,
}

DEFAULT_TTL = 300


class KlineCache:
    """
    Async SQLite-backed cache for OHLCV klines and derived volume averages.
    """

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None
        self._lock = asyncio.Lock()

    async def init(self):
        """Create tables if they don't exist."""
        self._db = await aiosqlite.connect(self.db_path)
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS klines (
                symbol TEXT NOT NULL,
                interval TEXT NOT NULL,
                cached_at REAL NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (symbol, interval)
            )
            """
        )
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS volume_averages (
                symbol TEXT PRIMARY KEY,
                avg_7d_daily_volume REAL,
                avg_hourly_volume REAL,
                updated_at REAL NOT NULL
            )
            """
        )
        await self._db.commit()
        logger.debug(f"KlineCache initialized at {self.db_path}")

    async def close(self):
        if self._db:
            await self._db.close()

    async def get_klines(
        self, symbol: str, interval: str
    ) -> Optional[list[dict]]:
        """Return cached klines if fresh, else None."""
        ttl = KLINE_TTL.get(interval, DEFAULT_TTL)
        async with self._lock:
            async with self._db.execute(
                "SELECT cached_at, data FROM klines WHERE symbol=? AND interval=?",
                (symbol, interval),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return None
        cached_at, data_json = row
        if time.time() - cached_at > ttl:
            return None
        return json.loads(data_json)

    async def set_klines(
        self, symbol: str, interval: str, klines: list[dict]
    ):
        """Store klines in cache."""
        async with self._lock:
            await self._db.execute(
                """
                INSERT OR REPLACE INTO klines (symbol, interval, cached_at, data)
                VALUES (?, ?, ?, ?)
                """,
                (symbol, interval, time.time(), json.dumps(klines)),
            )
            await self._db.commit()

    async def get_volume_averages(
        self, symbol: str, max_age_hours: float = 24
    ) -> Optional[dict]:
        """Return stored volume averages if recent enough."""
        async with self._lock:
            async with self._db.execute(
                "SELECT avg_7d_daily_volume, avg_hourly_volume, updated_at FROM volume_averages WHERE symbol=?",
                (symbol,),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return None
        avg_daily, avg_hourly, updated_at = row
        if time.time() - updated_at > max_age_hours * 3600:
            return None
        return {"avg_7d_daily_volume": avg_daily, "avg_hourly_volume": avg_hourly}

    async def set_volume_averages(
        self, symbol: str, avg_7d_daily: float, avg_hourly: float
    ):
        async with self._lock:
            await self._db.execute(
                """
                INSERT OR REPLACE INTO volume_averages
                    (symbol, avg_7d_daily_volume, avg_hourly_volume, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (symbol, avg_7d_daily, avg_hourly, time.time()),
            )
            await self._db.commit()

    async def get_or_fetch_klines(
        self,
        symbol: str,
        interval: str,
        fetch_fn,
    ) -> list[dict]:
        """
        Try cache first; if miss, call fetch_fn() and cache result.
        fetch_fn: async callable returning list[dict]
        """
        cached = await self.get_klines(symbol, interval)
        if cached is not None:
            return cached
        klines = await fetch_fn()
        if klines:
            await self.set_klines(symbol, interval, klines)
        return klines

    async def invalidate(self, symbol: str, interval: Optional[str] = None):
        """Force re-fetch by removing cache entry."""
        async with self._lock:
            if interval:
                await self._db.execute(
                    "DELETE FROM klines WHERE symbol=? AND interval=?",
                    (symbol, interval),
                )
            else:
                await self._db.execute(
                    "DELETE FROM klines WHERE symbol=?", (symbol,)
                )
            await self._db.commit()

    async def prune_old(self, max_age_seconds: int = 86400):
        """Remove entries older than max_age_seconds to prevent DB bloat."""
        cutoff = time.time() - max_age_seconds
        async with self._lock:
            await self._db.execute(
                "DELETE FROM klines WHERE cached_at < ?", (cutoff,)
            )
            await self._db.commit()
