"""
Market universe discovery and liquidity tiering.
Refreshes hourly. Filters to USDT pairs, excludes leveraged tokens.
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

# Exclude leveraged token suffixes
LEVERAGED_SUFFIXES = ("UP", "DOWN", "BULL", "BEAR", "3L", "3S", "2L", "2S")

# Volume tiers (24h USD volume)
TIER_A_MIN = 50_000_000   # >$50M: always full analysis
TIER_B_MIN = 5_000_000    # $5M-$50M: full analysis
TIER_C_MIN = 1_000_000    # $1M-$5M: quick screen only
# <$1M = Tier D, excluded


@dataclass
class MarketPair:
    symbol: str
    base_asset: str
    quote_asset: str
    price: float
    volume_24h_usdt: float
    price_change_pct_24h: float
    tier: str          # A, B, C
    is_watchlist: bool = False

    @property
    def is_priority(self) -> bool:
        """Watchlist items and Tier A always get priority."""
        return self.is_watchlist or self.tier == "A"


@dataclass
class Universe:
    pairs: list[MarketPair] = field(default_factory=list)
    last_refresh: float = 0.0
    total_scanned: int = 0

    @property
    def tier_a(self) -> list[MarketPair]:
        return [p for p in self.pairs if p.tier == "A"]

    @property
    def tier_b(self) -> list[MarketPair]:
        return [p for p in self.pairs if p.tier == "B"]

    @property
    def tier_c(self) -> list[MarketPair]:
        return [p for p in self.pairs if p.tier == "C"]

    @property
    def analysis_candidates(self) -> list[MarketPair]:
        """Tier A + B for full analysis. Watchlist always included."""
        seen = set()
        result = []
        for p in self.pairs:
            if p.symbol not in seen and (p.tier in ("A", "B") or p.is_watchlist):
                seen.add(p.symbol)
                result.append(p)
        return result

    @property
    def symbols(self) -> list[str]:
        return [p.symbol for p in self.pairs]

    def get(self, symbol: str) -> Optional[MarketPair]:
        for p in self.pairs:
            if p.symbol == symbol:
                return p
        return None

    @property
    def age_seconds(self) -> float:
        return time.time() - self.last_refresh if self.last_refresh else float("inf")


def build_universe(
    all_tickers: list[dict],
    watchlist: list[str],
    min_volume_usd: float = 1_000_000,
) -> Universe:
    """
    Filter and tier all Binance tickers into a tradeable universe.

    Steps:
    1. Keep USDT quote pairs only
    2. Exclude leveraged tokens
    3. Exclude pairs below min volume
    4. Tier by 24h volume
    5. Flag watchlist pairs
    """
    watchlist_set = set(watchlist)
    pairs = []

    for t in all_tickers:
        symbol: str = t.get("symbol", "")

        # USDT pairs only
        if not symbol.endswith("USDT"):
            continue

        base = symbol[:-4]  # strip USDT

        # Exclude leveraged tokens
        if any(base.endswith(suffix) for suffix in LEVERAGED_SUFFIXES):
            continue

        # Parse numbers safely
        try:
            price = float(t.get("lastPrice", 0))
            volume_usdt = float(t.get("quoteVolume", 0))  # already in USDT for USDT pairs
            change_pct = float(t.get("priceChangePercent", 0))
        except (ValueError, TypeError):
            continue

        if price <= 0 or volume_usdt < min_volume_usd:
            continue

        # Tier assignment
        if volume_usdt >= TIER_A_MIN:
            tier = "A"
        elif volume_usdt >= TIER_B_MIN:
            tier = "B"
        elif volume_usdt >= TIER_C_MIN:
            tier = "C"
        else:
            continue  # Tier D — skip

        pairs.append(
            MarketPair(
                symbol=symbol,
                base_asset=base,
                quote_asset="USDT",
                price=price,
                volume_24h_usdt=volume_usdt,
                price_change_pct_24h=change_pct,
                tier=tier,
                is_watchlist=symbol in watchlist_set,
            )
        )

    # Sort: watchlist first, then by volume desc
    pairs.sort(key=lambda p: (not p.is_watchlist, -p.volume_24h_usdt))

    universe = Universe(pairs=pairs, last_refresh=time.time(), total_scanned=len(all_tickers))

    logger.info(
        f"Universe built: {len(pairs)} pairs "
        f"(A:{len(universe.tier_a)} B:{len(universe.tier_b)} C:{len(universe.tier_c)}) "
        f"from {len(all_tickers)} total"
    )
    return universe
