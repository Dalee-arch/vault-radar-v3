"""
Market structure detection: BOS, CHoCH, trend direction.
Pure functions — data in, signal out. No state.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class TrendDirection(str, Enum):
    BULLISH = "Bullish"
    BEARISH = "Bearish"
    RANGING = "Ranging"


class StructureEvent(str, Enum):
    BOS_BULLISH = "BOS (Bullish)"       # New HH — continuation of uptrend
    BOS_BEARISH = "BOS (Bearish)"       # New LL — continuation of downtrend
    CHOCH_BULLISH = "CHoCH (Bullish)"   # First HH in downtrend — potential reversal
    CHOCH_BEARISH = "CHoCH (Bearish)"   # First LL in uptrend — potential reversal
    NONE = "None"


@dataclass
class SwingPoint:
    price: float
    open_time: int
    index: int
    kind: str   # "high" | "low"


@dataclass
class StructureState:
    trend: TrendDirection
    last_event: StructureEvent
    swing_highs: list[SwingPoint] = field(default_factory=list)
    swing_lows: list[SwingPoint] = field(default_factory=list)
    is_in_premium: bool = False      # price in upper half of swing range
    is_in_discount: bool = False     # price in lower half of swing range
    last_high: Optional[float] = None
    last_low: Optional[float] = None
    range_pct: float = 0.0           # current swing range size as % of price
    description: str = ""


def find_swings(klines: list[dict], strength: int = 1) -> tuple[list[SwingPoint], list[SwingPoint]]:
    """
    Identify swing highs and lows using n-candle pivot rule.
    strength=1 → basic 3-candle pivot (current > both neighbors)
    strength=2 → 5-candle pivot (stronger confirmation)
    """
    highs: list[SwingPoint] = []
    lows: list[SwingPoint] = []
    n = strength  # look n candles each side

    for i in range(n, len(klines) - n):
        # Swing high
        c_high = klines[i]["high"]
        if all(c_high > klines[i - j]["high"] for j in range(1, n + 1)) and \
           all(c_high > klines[i + j]["high"] for j in range(1, n + 1)):
            highs.append(SwingPoint(
                price=c_high,
                open_time=klines[i]["open_time"],
                index=i,
                kind="high",
            ))

        # Swing low
        c_low = klines[i]["low"]
        if all(c_low < klines[i - j]["low"] for j in range(1, n + 1)) and \
           all(c_low < klines[i + j]["low"] for j in range(1, n + 1)):
            lows.append(SwingPoint(
                price=c_low,
                open_time=klines[i]["open_time"],
                index=i,
                kind="low",
            ))

    return highs, lows


def detect_structure(klines_4h: list[dict]) -> StructureState:
    """
    Detect trend direction and last structure event from 4H candles.

    Algorithm:
    1. Find swing highs and lows (3-candle pivot)
    2. Determine trend from HH/HL or LH/LL sequence
    3. Classify last structure event (BOS or CHoCH)
    4. Determine if price is in premium or discount zone
    """
    if not klines_4h or len(klines_4h) < 10:
        return StructureState(
            trend=TrendDirection.RANGING,
            last_event=StructureEvent.NONE,
            description="Insufficient data",
        )

    # Use last 100 candles for structure
    working = klines_4h[-100:] if len(klines_4h) > 100 else klines_4h
    highs, lows = find_swings(working, strength=1)

    current_price = klines_4h[-1]["close"]

    if len(highs) < 2 or len(lows) < 2:
        # Try with just 1 swing confirmation if not enough pivots
        highs, lows = find_swings(working[:len(working)//2], strength=1)
        if len(highs) < 2 or len(lows) < 2:
            return StructureState(
                trend=TrendDirection.RANGING,
                last_event=StructureEvent.NONE,
                last_high=max((k["high"] for k in working[-20:]), default=current_price),
                last_low=min((k["low"] for k in working[-20:]), default=current_price),
                description="Not enough swing points — ranging/unclear",
            )

    last_high = highs[-1].price
    last_low = lows[-1].price
    prev_high = highs[-2].price
    prev_low = lows[-2].price

    hh = last_high > prev_high   # Higher High
    hl = last_low > prev_low     # Higher Low
    lh = last_high < prev_high   # Lower High
    ll = last_low < prev_low     # Lower Low

    # Determine trend
    if hh and hl:
        trend = TrendDirection.BULLISH
    elif lh and ll:
        trend = TrendDirection.BEARISH
    elif hh or hl:
        trend = TrendDirection.BULLISH  # lean bullish if mixed
    elif lh or ll:
        trend = TrendDirection.BEARISH  # lean bearish if mixed
    else:
        trend = TrendDirection.RANGING

    # Determine last structure event
    # BOS = continuation: new HH in uptrend, new LL in downtrend
    # CHoCH = first sign of reversal
    if trend == TrendDirection.BULLISH:
        if hh:
            last_event = StructureEvent.BOS_BULLISH
        else:
            last_event = StructureEvent.NONE
    elif trend == TrendDirection.BEARISH:
        if ll:
            last_event = StructureEvent.BOS_BEARISH
        else:
            last_event = StructureEvent.NONE
    else:
        # Check for CHoCH
        if hh and prev_low > lows[-3].price if len(lows) >= 3 else False:
            last_event = StructureEvent.CHOCH_BULLISH
        elif ll and prev_high < highs[-3].price if len(highs) >= 3 else False:
            last_event = StructureEvent.CHOCH_BEARISH
        else:
            last_event = StructureEvent.NONE

    # Premium/discount zones
    swing_range = last_high - last_low
    if swing_range > 0:
        midpoint = last_low + swing_range * 0.5
        is_in_premium = current_price > midpoint
        is_in_discount = current_price <= midpoint
        range_pct = swing_range / current_price * 100
    else:
        is_in_premium = False
        is_in_discount = False
        range_pct = 0.0

    # Build description
    zone = "premium zone" if is_in_premium else "discount zone"
    description = f"{trend.value} | {last_event.value} | Price in {zone}"
    if range_pct > 0:
        description += f" | Range: {range_pct:.1f}%"

    return StructureState(
        trend=trend,
        last_event=last_event,
        swing_highs=highs,
        swing_lows=lows,
        is_in_premium=is_in_premium,
        is_in_discount=is_in_discount,
        last_high=last_high,
        last_low=last_low,
        range_pct=range_pct,
        description=description,
    )
