"""
CT Intelligence Monitor — optional module.
Tracks token mentions from CoinGecko trending and RSS feeds.
Adds narrative context to technical setups.

This module is OPTIONAL. Core system works without it.
Enable with ct_monitor.enabled=true in config.yaml.
"""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import aiohttp

logger = logging.getLogger(__name__)

COINGECKO_TRENDING_URL = "https://api.coingecko.com/api/v3/search/trending"

# RSS feeds from CT blogs/newsletters
CT_RSS_FEEDS = [
    "https://cryptohayes.substack.com/feed",
]

# CT voices to track (scraping excluded for simplicity — use mentions aggregator)
CT_VOICES = [
    "zachxbt", "lookonchain", "intikicowen", "woonomic",
    "LynAldenContact", "CryptoCred", "CryptoDonAlt",
    "Pentosh1", "raborektcapital", "CryptoHayes",
]


@dataclass
class Mention:
    symbol: str
    source: str          # "coingecko_trending" | "rss" | "manual"
    timestamp: float
    weight: float = 1.0  # decays over time
    context: str = ""


@dataclass
class CTState:
    mentions: list[Mention] = field(default_factory=list)
    last_updated: float = 0.0
    trending_coins: list[str] = field(default_factory=list)

    def get_mention_score(self, symbol: str, decay_hours: float = 24) -> float:
        """
        Score for a symbol based on mentions with time decay.
        Mentions older than decay_hours get 0 weight.
        Between 0 and decay_hours: linear decay.
        """
        now = time.time()
        total = 0.0
        base_symbol = symbol.replace("USDT", "").upper()

        for m in self.mentions:
            if m.symbol.upper() != base_symbol:
                continue
            age_hours = (now - m.timestamp) / 3600
            if age_hours > decay_hours:
                continue
            decay = 1.0 - (age_hours / decay_hours)
            total += m.weight * decay

        return round(total, 2)

    def get_trending_symbols(self) -> list[str]:
        return [s + "USDT" for s in self.trending_coins]


class CTMonitor:
    """
    Optional CT intelligence layer.
    Runs every 30 minutes. Results stored in memory (no DB needed).
    """

    def __init__(self, config: dict):
        self.cfg = config
        self.enabled = config.get("enabled", False)
        self.scan_interval = config.get("scan_interval_minutes", 30) * 60
        self.decay_hours = config.get("mention_decay_hours", 24)
        self.state = CTState()
        self._session: Optional[aiohttp.ClientSession] = None

    async def __aenter__(self):
        if self.enabled:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                headers={"User-Agent": "VaultRadar/3.0"},
            )
        return self

    async def __aexit__(self, *args):
        if self._session:
            await self._session.close()

    async def update(self) -> CTState:
        """Fetch fresh CT data. Called every scan_interval."""
        if not self.enabled:
            return self.state

        tasks = [self._fetch_coingecko_trending()]
        if CT_RSS_FEEDS:
            tasks.append(self._fetch_rss_mentions())

        await asyncio.gather(*tasks, return_exceptions=True)

        self._decay_old_mentions()
        self.state.last_updated = time.time()
        logger.info(
            f"CT Monitor updated: {len(self.state.trending_coins)} trending, "
            f"{len(self.state.mentions)} mentions"
        )
        return self.state

    async def _fetch_coingecko_trending(self):
        """Fetch trending coins from CoinGecko free API."""
        if not self._session:
            return
        try:
            async with self._session.get(COINGECKO_TRENDING_URL) as resp:
                if resp.status != 200:
                    return
                data = await resp.json()
                coins = data.get("coins", [])
                self.state.trending_coins = [
                    c["item"]["symbol"].upper()
                    for c in coins
                    if c.get("item", {}).get("symbol")
                ]
                # Add trending as mentions
                now = time.time()
                for sym in self.state.trending_coins:
                    self.state.mentions.append(Mention(
                        symbol=sym,
                        source="coingecko_trending",
                        timestamp=now,
                        weight=0.5,
                        context="CoinGecko trending",
                    ))
        except Exception as e:
            logger.debug(f"CoinGecko trending fetch failed: {e}")

    async def _fetch_rss_mentions(self):
        """Parse RSS feeds for token mentions."""
        if not self._session:
            return

        # Simple symbol extraction regex
        symbol_pattern = re.compile(r"\b([A-Z]{2,8})\b")

        for feed_url in CT_RSS_FEEDS:
            try:
                async with self._session.get(feed_url) as resp:
                    if resp.status != 200:
                        continue
                    text = await resp.text()
                    now = time.time()

                    # Extract uppercase words that look like tickers
                    found = symbol_pattern.findall(text)
                    # Filter to known crypto symbols (simple heuristic)
                    crypto_keywords = set(found) - {
                        "THE", "AND", "FOR", "NOT", "ARE", "BUT", "ALL",
                        "USD", "ETF", "API", "RSS", "HTML", "HTTP", "HTTPS",
                        "BTC", "ETH",  # These are OK but we don't boost just from RSS
                    }

                    for sym in crypto_keywords:
                        if len(sym) >= 2 and len(sym) <= 8:
                            self.state.mentions.append(Mention(
                                symbol=sym,
                                source=f"rss:{feed_url[:40]}",
                                timestamp=now,
                                weight=0.3,
                                context=f"Mentioned in {feed_url[:40]}",
                            ))
            except Exception as e:
                logger.debug(f"RSS feed {feed_url} failed: {e}")

    def _decay_old_mentions(self):
        """Remove mentions older than 2x decay window."""
        cutoff = time.time() - self.decay_hours * 3600 * 2
        self.state.mentions = [m for m in self.state.mentions if m.timestamp > cutoff]

    def should_update(self) -> bool:
        """Check if it's time to fetch fresh CT data."""
        return time.time() - self.state.last_updated > self.scan_interval

    def boost_for_symbol(self, symbol: str) -> int:
        """
        Returns confidence boost points (0 or config boost_points)
        if the symbol has meaningful CT presence.
        """
        if not self.enabled:
            return 0
        score = self.state.get_mention_score(symbol, self.decay_hours)
        if score >= 1.0:
            return self.cfg.get("boost_points", 10)
        return 0

    def get_narrative(self, symbol: str) -> str:
        """Return a brief narrative note for a symbol."""
        if not self.enabled:
            return ""
        base = symbol.replace("USDT", "").upper()
        if base in [s.upper() for s in self.state.trending_coins]:
            return f"{base} is CoinGecko trending"
        score = self.state.get_mention_score(symbol, self.decay_hours)
        if score > 0:
            return f"CT mentions: {score:.1f} (last 24h)"
        return "No CT narrative detected"
