"""
Key level detection: Order Blocks, Fair Value Gaps, S/R levels, EMA dynamic levels.
Pure functions — data in, signal out. No state.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class LevelType(str, Enum):
    ORDER_BLOCK_BULL = "Bullish OB"
    ORDER_BLOCK_BEAR = "Bearish OB"
    FVG_BULL = "Bullish FVG"
    FVG_BEAR = "Bearish FVG"
    EQUAL_HIGHS = "Equal Highs (Liquidity)"
    EQUAL_LOWS = "Equal Lows (Liquidity)"
    EMA50 = "EMA 50"
    EMA200 = "EMA 200"
    SWING_HIGH = "Swing High"
    SWING_LOW = "Swing Low"


@dataclass
class Level:
    type: LevelType
    zone_low: float
    zone_high: float
    distance_pct: float    # % distance from current price
    is_above: bool         # True if level is above current price
    timeframe: str         # "4H" | "1H"
    strength: int          # 1-3, higher = more important
    description: str = ""

    @property
    def midpoint(self) -> float:
        return (self.zone_low + self.zone_high) / 2

    @property
    def is_nearby(self) -> bool:
        """Level within 3% of price."""
        return self.distance_pct <= 3.0

    @property
    def is_very_nearby(self) -> bool:
        """Level within 1% of price."""
        return self.distance_pct <= 1.0


def _ema(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        return [float("nan")] * len(values)
    k = 2 / (period + 1)
    emas = [float("nan")] * (period - 1)
    emas.append(sum(values[:period]) / period)
    for v in values[period:]:
        emas.append(v * k + emas[-1] * (1 - k))
    return emas


def _atr(klines: list[dict], period: int = 14) -> float:
    """Average True Range."""
    if len(klines) < period + 1:
        return 0.0
    trs = []
    for i in range(1, len(klines)):
        high = klines[i]["high"]
        low = klines[i]["low"]
        prev_close = klines[i - 1]["close"]
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
    return sum(trs[-period:]) / period


def _find_order_blocks(
    klines: list[dict],
    atr: float,
    timeframe: str,
    current_price: float,
) -> list[Level]:
    """
    Order Block detection.

    Bullish OB: Last red candle before a strong green displacement
    Bearish OB: Last green candle before a strong red displacement

    "Strong displacement" = next candle body > 1.5x ATR
    """
    levels = []
    if not klines or len(klines) < 5 or atr <= 0:
        return levels

    # Look at last 50 candles
    working = klines[-50:]

    for i in range(len(working) - 2):
        c = working[i]
        c_next = working[i + 1]

        c_body = abs(c["close"] - c["open"])
        next_body = abs(c_next["close"] - c_next["open"])

        if next_body < 1.5 * atr:
            continue  # not a strong displacement

        # Bullish OB: red candle followed by strong green
        if c["close"] < c["open"] and c_next["close"] > c_next["open"]:
            zone_low = min(c["open"], c["close"])
            zone_high = max(c["open"], c["close"])

            # Check if zone is still "untested" (price hasn't closed back inside)
            subsequent = working[i + 2:]
            tested = any(
                k["low"] <= zone_high and k["high"] >= zone_low
                for k in subsequent
            )
            if tested:
                continue

            dist = abs(current_price - (zone_low + zone_high) / 2) / current_price * 100
            levels.append(Level(
                type=LevelType.ORDER_BLOCK_BULL,
                zone_low=zone_low,
                zone_high=zone_high,
                distance_pct=dist,
                is_above=zone_high > current_price,
                timeframe=timeframe,
                strength=2,
                description=f"Bullish OB @ ${zone_low:.4f}-${zone_high:.4f} ({timeframe})",
            ))

        # Bearish OB: green candle followed by strong red
        elif c["close"] > c["open"] and c_next["close"] < c_next["open"]:
            zone_low = min(c["open"], c["close"])
            zone_high = max(c["open"], c["close"])

            subsequent = working[i + 2:]
            tested = any(
                k["low"] <= zone_high and k["high"] >= zone_low
                for k in subsequent
            )
            if tested:
                continue

            dist = abs(current_price - (zone_low + zone_high) / 2) / current_price * 100
            levels.append(Level(
                type=LevelType.ORDER_BLOCK_BEAR,
                zone_low=zone_low,
                zone_high=zone_high,
                distance_pct=dist,
                is_above=zone_high > current_price,
                timeframe=timeframe,
                strength=2,
                description=f"Bearish OB @ ${zone_low:.4f}-${zone_high:.4f} ({timeframe})",
            ))

    return levels


def _find_fvgs(
    klines: list[dict],
    timeframe: str,
    current_price: float,
) -> list[Level]:
    """
    Fair Value Gap detection (3-candle pattern).

    Bullish FVG: candle[i].high < candle[i+2].low (gap up)
    Bearish FVG: candle[i].low > candle[i+2].high (gap down)

    Only track unfilled gaps (price hasn't returned to fill).
    """
    levels = []
    if not klines or len(klines) < 5:
        return levels

    working = klines[-50:]

    for i in range(len(working) - 2):
        c1, c2, c3 = working[i], working[i + 1], working[i + 2]

        # Bullish FVG: gap between c1.high and c3.low
        if c1["high"] < c3["low"]:
            zone_low = c1["high"]
            zone_high = c3["low"]
            gap_size = zone_high - zone_low
            if gap_size / current_price < 0.001:  # ignore tiny gaps <0.1%
                continue

            # Check if filled (price has visited the gap)
            subsequent = working[i + 3:]
            filled = any(k["low"] <= zone_high and k["high"] >= zone_low for k in subsequent)
            if filled:
                continue

            dist = abs(current_price - (zone_low + zone_high) / 2) / current_price * 100
            levels.append(Level(
                type=LevelType.FVG_BULL,
                zone_low=zone_low,
                zone_high=zone_high,
                distance_pct=dist,
                is_above=zone_high > current_price,
                timeframe=timeframe,
                strength=1,
                description=f"Bullish FVG @ ${zone_low:.4f}-${zone_high:.4f} ({timeframe})",
            ))

        # Bearish FVG: gap between c3.high and c1.low
        elif c1["low"] > c3["high"]:
            zone_low = c3["high"]
            zone_high = c1["low"]
            gap_size = zone_high - zone_low
            if gap_size / current_price < 0.001:
                continue

            subsequent = working[i + 3:]
            filled = any(k["low"] <= zone_high and k["high"] >= zone_low for k in subsequent)
            if filled:
                continue

            dist = abs(current_price - (zone_low + zone_high) / 2) / current_price * 100
            levels.append(Level(
                type=LevelType.FVG_BEAR,
                zone_low=zone_low,
                zone_high=zone_high,
                distance_pct=dist,
                is_above=zone_high > current_price,
                timeframe=timeframe,
                strength=1,
                description=f"Bearish FVG @ ${zone_low:.4f}-${zone_high:.4f} ({timeframe})",
            ))

    return levels


def _find_equal_levels(
    klines: list[dict],
    timeframe: str,
    current_price: float,
    tolerance_pct: float = 0.3,
) -> list[Level]:
    """
    Equal highs and lows (liquidity pools).
    Two or more swing points within tolerance_pct of each other.
    """
    levels = []
    if not klines or len(klines) < 10:
        return levels

    working = klines[-60:]
    highs = [k["high"] for k in working]
    lows = [k["low"] for k in working]

    # Find clusters of equal highs
    checked_highs = set()
    for i, h1 in enumerate(highs):
        if i in checked_highs:
            continue
        cluster = [h1]
        for j, h2 in enumerate(highs[i + 1:], i + 1):
            if abs(h1 - h2) / h1 * 100 <= tolerance_pct:
                cluster.append(h2)
                checked_highs.add(j)
        if len(cluster) >= 2:
            zone_mid = sum(cluster) / len(cluster)
            zone_low = min(cluster) * (1 - tolerance_pct / 100)
            zone_high = max(cluster) * (1 + tolerance_pct / 100)
            dist = abs(current_price - zone_mid) / current_price * 100
            levels.append(Level(
                type=LevelType.EQUAL_HIGHS,
                zone_low=zone_low,
                zone_high=zone_high,
                distance_pct=dist,
                is_above=zone_mid > current_price,
                timeframe=timeframe,
                strength=min(len(cluster), 3),
                description=f"Equal Highs @ ${zone_mid:.4f} ({len(cluster)} touches, {timeframe})",
            ))

    # Find clusters of equal lows
    checked_lows = set()
    for i, l1 in enumerate(lows):
        if i in checked_lows:
            continue
        cluster = [l1]
        for j, l2 in enumerate(lows[i + 1:], i + 1):
            if abs(l1 - l2) / l1 * 100 <= tolerance_pct:
                cluster.append(l2)
                checked_lows.add(j)
        if len(cluster) >= 2:
            zone_mid = sum(cluster) / len(cluster)
            zone_low = min(cluster) * (1 - tolerance_pct / 100)
            zone_high = max(cluster) * (1 + tolerance_pct / 100)
            dist = abs(current_price - zone_mid) / current_price * 100
            levels.append(Level(
                type=LevelType.EQUAL_LOWS,
                zone_low=zone_low,
                zone_high=zone_high,
                distance_pct=dist,
                is_above=zone_mid > current_price,
                timeframe=timeframe,
                strength=min(len(cluster), 3),
                description=f"Equal Lows @ ${zone_mid:.4f} ({len(cluster)} touches, {timeframe})",
            ))

    return levels


def find_key_levels(
    klines_4h: list[dict],
    klines_1h: Optional[list[dict]] = None,
) -> list[Level]:
    """
    Find all key levels: OBs, FVGs, equal highs/lows, EMAs.
    Returns sorted by proximity to current price.
    """
    if not klines_4h:
        return []

    current_price = klines_4h[-1]["close"]
    all_levels: list[Level] = []

    atr_4h = _atr(klines_4h)

    # 4H levels
    all_levels.extend(_find_order_blocks(klines_4h, atr_4h, "4H", current_price))
    all_levels.extend(_find_fvgs(klines_4h, "4H", current_price))
    all_levels.extend(_find_equal_levels(klines_4h, "4H", current_price))

    # 1H levels (supplementary)
    if klines_1h:
        atr_1h = _atr(klines_1h)
        all_levels.extend(_find_order_blocks(klines_1h, atr_1h, "1H", current_price))
        all_levels.extend(_find_fvgs(klines_1h, "1H", current_price))

    # EMA dynamic levels
    closes_4h = [k["close"] for k in klines_4h]

    if len(closes_4h) >= 50:
        ema50 = _ema(closes_4h, 50)[-1]
        dist = abs(current_price - ema50) / current_price * 100
        all_levels.append(Level(
            type=LevelType.EMA50,
            zone_low=ema50 * 0.998,
            zone_high=ema50 * 1.002,
            distance_pct=dist,
            is_above=ema50 > current_price,
            timeframe="4H",
            strength=2,
            description=f"4H EMA50 @ ${ema50:.4f}",
        ))

    if len(closes_4h) >= 200:
        ema200 = _ema(closes_4h, 200)[-1]
        dist = abs(current_price - ema200) / current_price * 100
        all_levels.append(Level(
            type=LevelType.EMA200,
            zone_low=ema200 * 0.998,
            zone_high=ema200 * 1.002,
            distance_pct=dist,
            is_above=ema200 > current_price,
            timeframe="4H",
            strength=3,
            description=f"4H EMA200 @ ${ema200:.4f}",
        ))

    # Sort by distance (closest first)
    all_levels.sort(key=lambda l: l.distance_pct)
    return all_levels


def nearest_level(levels: list[Level], max_dist_pct: float = 5.0) -> Optional[Level]:
    """Return the nearest level within max_dist_pct."""
    nearby = [l for l in levels if l.distance_pct <= max_dist_pct]
    return nearby[0] if nearby else None
