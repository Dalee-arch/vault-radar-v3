"""
Momentum analysis: RSI, EMA alignment, volume trend, divergence.
Pure functions — data in, signal out. No state.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class EMAAlignment(str, Enum):
    FULL_BULL = "Full Bull Stack"      # 9 > 21 > 50 — strongest
    PARTIAL_BULL = "Partial Bull"      # 9 > 21 or 21 > 50
    NEUTRAL = "Neutral"
    PARTIAL_BEAR = "Partial Bear"
    FULL_BEAR = "Full Bear Stack"      # 9 < 21 < 50 — strongest bear


@dataclass
class MomentumState:
    rsi_4h: float
    rsi_1h: float
    ema9: float
    ema21: float
    ema50: float
    ema_alignment: EMAAlignment
    rsi_divergence: bool              # bullish divergence detected
    rsi_divergence_type: str          # "bullish" | "bearish" | "none"
    volume_bias: str                  # "bullish" | "bearish" | "neutral"
    volume_bias_ratio: float          # up_vol / down_vol
    is_overbought: bool               # RSI 4H > 70
    is_oversold: bool                 # RSI 4H < 30
    momentum_score: int               # 0-20 contribution to confidence
    signals: list[str] = field(default_factory=list)


def _ema(values: list[float], period: int) -> list[float]:
    """EMA calculation without TA-Lib."""
    if len(values) < period:
        return [float("nan")] * len(values)
    k = 2 / (period + 1)
    emas = [float("nan")] * (period - 1)
    emas.append(sum(values[:period]) / period)
    for v in values[period:]:
        emas.append(v * k + emas[-1] * (1 - k))
    return emas


def _rsi(closes: list[float], period: int = 14) -> float:
    """RSI with Wilder smoothing."""
    if len(closes) < period + 1:
        return 50.0
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0) for d in deltas]
    losses = [max(-d, 0) for d in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    return 100 - (100 / (1 + avg_gain / avg_loss))


def _detect_rsi_divergence(
    klines: list[dict],
    rsi_period: int = 14,
    lookback: int = 30,
) -> str:
    """
    Detect RSI divergence over last `lookback` candles.

    Bullish divergence: price makes lower low, RSI makes higher low
    Bearish divergence: price makes higher high, RSI makes lower high

    Returns: "bullish" | "bearish" | "none"
    """
    if len(klines) < max(lookback, rsi_period + 2):
        return "none"

    working = klines[-lookback:]
    closes = [k["close"] for k in working]
    highs = [k["high"] for k in working]
    lows = [k["low"] for k in working]

    # Compute RSI for each candle
    full_closes = [k["close"] for k in klines[-(lookback + rsi_period + 5) :]]
    rsi_values = []
    for i in range(len(full_closes)):
        if i >= rsi_period:
            rsi_values.append(_rsi(full_closes[: i + 1]))
        else:
            rsi_values.append(50.0)
    rsi_working = rsi_values[-lookback:]

    # Find last two price lows and their RSI values
    price_lows = []
    rsi_at_lows = []
    for i in range(1, len(lows) - 1):
        if lows[i] < lows[i - 1] and lows[i] < lows[i + 1]:
            price_lows.append(lows[i])
            rsi_at_lows.append(rsi_working[i])

    # Find last two price highs and their RSI values
    price_highs = []
    rsi_at_highs = []
    for i in range(1, len(highs) - 1):
        if highs[i] > highs[i - 1] and highs[i] > highs[i + 1]:
            price_highs.append(highs[i])
            rsi_at_highs.append(rsi_working[i])

    # Check bullish divergence: price LL but RSI HL
    if len(price_lows) >= 2 and len(rsi_at_lows) >= 2:
        price_lower_low = price_lows[-1] < price_lows[-2]
        rsi_higher_low = rsi_at_lows[-1] > rsi_at_lows[-2]
        if price_lower_low and rsi_higher_low:
            return "bullish"

    # Check bearish divergence: price HH but RSI LH
    if len(price_highs) >= 2 and len(rsi_at_highs) >= 2:
        price_higher_high = price_highs[-1] > price_highs[-2]
        rsi_lower_high = rsi_at_highs[-1] < rsi_at_highs[-2]
        if price_higher_high and rsi_lower_high:
            return "bearish"

    return "none"


def read_momentum(
    klines_4h: list[dict],
    klines_1h: Optional[list[dict]] = None,
) -> MomentumState:
    """
    Full momentum assessment: RSI, EMA stack, divergence, volume bias.
    """
    if not klines_4h or len(klines_4h) < 55:
        return MomentumState(
            rsi_4h=50.0, rsi_1h=50.0,
            ema9=0, ema21=0, ema50=0,
            ema_alignment=EMAAlignment.NEUTRAL,
            rsi_divergence=False, rsi_divergence_type="none",
            volume_bias="neutral", volume_bias_ratio=1.0,
            is_overbought=False, is_oversold=False,
            momentum_score=10,
            signals=["Insufficient data"],
        )

    closes_4h = [k["close"] for k in klines_4h]
    signals = []
    momentum_score = 0

    # --- RSI 4H ---
    rsi_4h = _rsi(closes_4h)

    # --- RSI 1H ---
    rsi_1h = 50.0
    if klines_1h and len(klines_1h) >= 15:
        closes_1h = [k["close"] for k in klines_1h]
        rsi_1h = _rsi(closes_1h)

    # --- EMA alignment ---
    ema9_series = _ema(closes_4h, 9)
    ema21_series = _ema(closes_4h, 21)
    ema50_series = _ema(closes_4h, 50)

    ema9 = ema9_series[-1]
    ema21 = ema21_series[-1]
    ema50 = ema50_series[-1]

    bull_stack = ema9 > ema21 > ema50
    bear_stack = ema9 < ema21 < ema50
    partial_bull = (ema9 > ema21) or (ema21 > ema50)
    partial_bear = (ema9 < ema21) or (ema21 < ema50)

    if bull_stack:
        ema_alignment = EMAAlignment.FULL_BULL
        signals.append("EMA full bull stack (9>21>50)")
        momentum_score += 7
    elif bear_stack:
        ema_alignment = EMAAlignment.FULL_BEAR
        signals.append("EMA full bear stack (9<21<50) ⚠️")
    elif partial_bull:
        ema_alignment = EMAAlignment.PARTIAL_BULL
        signals.append("EMA partial bull alignment")
        momentum_score += 3
    elif partial_bear:
        ema_alignment = EMAAlignment.PARTIAL_BEAR
        signals.append("EMA partial bear alignment")
    else:
        ema_alignment = EMAAlignment.NEUTRAL

    # --- RSI signals ---
    is_overbought = rsi_4h > 70
    is_oversold = rsi_4h < 30

    if rsi_4h > 60:
        signals.append(f"4H RSI {rsi_4h:.1f} — strong upward momentum")
        momentum_score += 5
    elif rsi_4h < 40:
        signals.append(f"4H RSI {rsi_4h:.1f} — weak/selling momentum ⚠️")
    elif 45 <= rsi_4h <= 55:
        signals.append(f"4H RSI {rsi_4h:.1f} — neutral")

    if is_overbought:
        signals.append(f"4H RSI overbought ({rsi_4h:.1f}) — caution on longs")
    if is_oversold:
        signals.append(f"4H RSI oversold ({rsi_4h:.1f}) — potential bounce zone")
        momentum_score += 3  # oversold at support = bullish potential

    # --- RSI divergence ---
    divergence_type = _detect_rsi_divergence(klines_4h)
    rsi_divergence = divergence_type != "none"
    if divergence_type == "bullish":
        signals.append("Bullish RSI divergence on 4H (price LL, RSI HL)")
        momentum_score += 8
    elif divergence_type == "bearish":
        signals.append("Bearish RSI divergence on 4H (price HH, RSI LH)")

    # Check 1H divergence too
    if klines_1h and len(klines_1h) >= 20:
        div_1h = _detect_rsi_divergence(klines_1h)
        if div_1h == "bullish" and divergence_type != "bullish":
            signals.append("Bullish RSI divergence on 1H")
            momentum_score += 4
        elif div_1h == "bearish" and divergence_type != "bearish":
            signals.append("Bearish RSI divergence on 1H")

    # --- Volume bias ---
    recent = klines_4h[-20:]
    up_vols = [k["volume"] for k in recent if k["close"] > k["open"]]
    down_vols = [k["volume"] for k in recent if k["close"] < k["open"]]
    avg_up = sum(up_vols) / len(up_vols) if up_vols else 0.0
    avg_down = sum(down_vols) / len(down_vols) if down_vols else 0.0

    if avg_down > 0:
        vol_ratio = avg_up / avg_down
    else:
        vol_ratio = 2.0

    if vol_ratio > 1.3:
        volume_bias = "bullish"
        signals.append(f"Volume bias bullish (up/down ratio: {vol_ratio:.2f})")
        momentum_score += 5  # max contribution
    elif vol_ratio < 0.77:
        volume_bias = "bearish"
        signals.append(f"Volume bias bearish (up/down ratio: {vol_ratio:.2f}) ⚠️")
    else:
        volume_bias = "neutral"

    momentum_score = min(momentum_score, 20)

    return MomentumState(
        rsi_4h=rsi_4h,
        rsi_1h=rsi_1h,
        ema9=ema9,
        ema21=ema21,
        ema50=ema50,
        ema_alignment=ema_alignment,
        rsi_divergence=rsi_divergence,
        rsi_divergence_type=divergence_type,
        volume_bias=volume_bias,
        volume_bias_ratio=vol_ratio,
        is_overbought=is_overbought,
        is_oversold=is_oversold,
        momentum_score=momentum_score,
        signals=signals,
    )
