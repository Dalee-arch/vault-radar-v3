"""
BTC Regime Detection — THE FIRST FILTER.

Every scan starts here. Regime determines whether alt signals are allowed at all.
RISK_OFF = no alt setups surface. Period.
"""

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

logger = logging.getLogger(__name__)


class RegimeLabel(str, Enum):
    RISK_ON = "RISK_ON"
    TRANSITIONAL = "TRANSITIONAL"
    RISK_OFF = "RISK_OFF"


@dataclass
class RegimeState:
    label: RegimeLabel
    confidence: int                    # 0-100
    evidence: list[str] = field(default_factory=list)
    alt_modifier: float = 1.0          # multiplier applied to all alt confidence scores
    btc_price: float = 0.0
    btc_trend: str = ""                # "bullish" | "bearish" | "ranging"
    btc_rsi: float = 0.0

    @property
    def is_risk_on(self) -> bool:
        return self.label == RegimeLabel.RISK_ON

    @property
    def is_risk_off(self) -> bool:
        return self.label == RegimeLabel.RISK_OFF

    @property
    def is_transitional(self) -> bool:
        return self.label == RegimeLabel.TRANSITIONAL

    def summary(self) -> str:
        label_icons = {
            RegimeLabel.RISK_ON: "🟢",
            RegimeLabel.TRANSITIONAL: "🟡",
            RegimeLabel.RISK_OFF: "🔴",
        }
        icon = label_icons[self.label]
        return f"{icon} {self.label.value} ({self.confidence}%)"


def _ema(values: list[float], period: int) -> list[float]:
    """Simple EMA calculation without TA-Lib."""
    if len(values) < period:
        return [float("nan")] * len(values)
    k = 2 / (period + 1)
    emas = [float("nan")] * (period - 1)
    emas.append(sum(values[:period]) / period)  # seed with SMA
    for v in values[period:]:
        emas.append(v * k + emas[-1] * (1 - k))
    return emas


def _rsi(closes: list[float], period: int = 14) -> float:
    """RSI of last period using Wilder smoothing."""
    if len(closes) < period + 1:
        return 50.0
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [d if d > 0 else 0 for d in deltas]
    losses = [-d if d < 0 else 0 for d in deltas]

    # Initial averages
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    # Wilder smoothing for remaining
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def _find_swing_highs_lows(
    klines: list[dict],
) -> tuple[list[dict], list[dict]]:
    """
    3-candle pivot detection.
    Swing high: candle[i].high > candle[i-1].high AND candle[i].high > candle[i+1].high
    Swing low:  candle[i].low  < candle[i-1].low  AND candle[i].low  < candle[i+1].low
    """
    highs, lows = [], []
    for i in range(1, len(klines) - 1):
        c_prev, c_cur, c_next = klines[i - 1], klines[i], klines[i + 1]
        if c_cur["high"] > c_prev["high"] and c_cur["high"] > c_next["high"]:
            highs.append({"price": c_cur["high"], "time": c_cur["open_time"], "index": i})
        if c_cur["low"] < c_prev["low"] and c_cur["low"] < c_next["low"]:
            lows.append({"price": c_cur["low"], "time": c_cur["open_time"], "index": i})
    return highs, lows


def _detect_structure_trend(highs: list[dict], lows: list[dict]) -> str:
    """
    Classify trend from swing sequence.
    Returns: "bullish" | "bearish" | "ranging"
    """
    if len(highs) < 2 or len(lows) < 2:
        return "ranging"

    last_two_highs = highs[-2:]
    last_two_lows = lows[-2:]

    hh = last_two_highs[-1]["price"] > last_two_highs[-2]["price"]  # Higher High
    hl = last_two_lows[-1]["price"] > last_two_lows[-2]["price"]    # Higher Low
    lh = last_two_highs[-1]["price"] < last_two_highs[-2]["price"]  # Lower High
    ll = last_two_lows[-1]["price"] < last_two_lows[-2]["price"]    # Lower Low

    if hh and hl:
        return "bullish"
    if lh and ll:
        return "bearish"
    return "ranging"


def detect_regime(
    klines_4h: list[dict],
    klines_1d: list[dict],
) -> RegimeState:
    """
    Classify BTC market regime using 5 factors:

    1. BTC 4H: price vs 50 EMA
    2. BTC 4H: last swing structure (HH+HL = bullish, LH+LL = bearish)
    3. BTC Daily: price vs 200 EMA (macro health)
    4. BTC 4H: RSI position (>60 strong, 40-60 neutral, <40 weak)
    5. 4H volume trend: up-candle volume > down-candle volume

    Scoring: 5 factors → bullish count → regime label
    """
    evidence = []
    bullish_count = 0
    bearish_count = 0

    if not klines_4h or len(klines_4h) < 55:
        logger.warning("Insufficient 4H klines for regime detection, defaulting TRANSITIONAL")
        return RegimeState(
            label=RegimeLabel.TRANSITIONAL,
            confidence=40,
            evidence=["Insufficient data for regime detection"],
            alt_modifier=0.5,
        )

    closes_4h = [k["close"] for k in klines_4h]
    volumes_4h = [k["volume"] for k in klines_4h]
    current_price = closes_4h[-1]

    # --- Factor 1: 4H price vs 50 EMA ---
    ema50_series = _ema(closes_4h, 50)
    ema50 = ema50_series[-1]
    if current_price > ema50:
        bullish_count += 1
        pct_above = (current_price - ema50) / ema50 * 100
        evidence.append(f"Price {pct_above:.1f}% above 4H EMA50 (${ema50:,.2f})")
    else:
        bearish_count += 1
        pct_below = (ema50 - current_price) / ema50 * 100
        evidence.append(f"Price {pct_below:.1f}% BELOW 4H EMA50 (${ema50:,.2f}) ⚠️")

    # --- Factor 2: 4H swing structure ---
    swing_highs, swing_lows = _find_swing_highs_lows(klines_4h[-60:])
    trend = _detect_structure_trend(swing_highs, swing_lows)
    if trend == "bullish":
        bullish_count += 1
        evidence.append("4H structure: HH+HL sequence (bullish)")
    elif trend == "bearish":
        bearish_count += 1
        evidence.append("4H structure: LH+LL sequence (bearish) ⚠️")
    else:
        evidence.append("4H structure: ranging/unclear")

    # --- Factor 3: Daily price vs 200 EMA ---
    if klines_1d and len(klines_1d) >= 201:
        closes_1d = [k["close"] for k in klines_1d]
        ema200_series = _ema(closes_1d, 200)
        ema200 = ema200_series[-1]
        daily_close = closes_1d[-1]
        if daily_close > ema200:
            bullish_count += 1
            pct_above = (daily_close - ema200) / ema200 * 100
            evidence.append(f"Daily price {pct_above:.1f}% above 200 EMA (macro bullish)")
        else:
            bearish_count += 1
            pct_below = (ema200 - daily_close) / ema200 * 100
            evidence.append(f"Daily price {pct_below:.1f}% BELOW 200 EMA (macro bearish) ⚠️")
    else:
        evidence.append("Daily 200 EMA: insufficient data (neutral)")

    # --- Factor 4: 4H RSI ---
    rsi = _rsi(closes_4h)
    if rsi > 60:
        bullish_count += 1
        evidence.append(f"4H RSI {rsi:.1f} — strong momentum")
    elif rsi < 40:
        bearish_count += 1
        evidence.append(f"4H RSI {rsi:.1f} — weak momentum ⚠️")
    else:
        evidence.append(f"4H RSI {rsi:.1f} — neutral zone")

    # --- Factor 5: Volume trend (up-candle vs down-candle volume) ---
    recent = klines_4h[-20:]
    up_vol = [k["volume"] for k in recent if k["close"] > k["open"]]
    down_vol = [k["volume"] for k in recent if k["close"] < k["open"]]
    avg_up = sum(up_vol) / len(up_vol) if up_vol else 0
    avg_down = sum(down_vol) / len(down_vol) if down_vol else 0

    if avg_up > avg_down * 1.2:
        bullish_count += 1
        evidence.append(f"Volume bullish: up-candle avg {avg_up:.0f} vs down {avg_down:.0f}")
    elif avg_down > avg_up * 1.2:
        bearish_count += 1
        evidence.append(f"Volume bearish: down-candle avg {avg_down:.0f} vs up {avg_up:.0f} ⚠️")
    else:
        evidence.append("Volume: balanced (neutral)")

    # --- Map to regime ---
    total_signals = bullish_count + bearish_count
    if total_signals == 0:
        total_signals = 1  # prevent div-by-zero

    if bullish_count >= 4:
        # 4 or 5 bullish → RISK_ON
        conf = 70 + bullish_count * 3  # 82 or 85
        label = RegimeLabel.RISK_ON
        alt_modifier = 1.0
    elif bullish_count >= 3 and bearish_count <= 1:
        # 3 bullish, ≤1 bearish → RISK_ON but lower confidence
        conf = 65 + bullish_count * 2
        label = RegimeLabel.RISK_ON
        alt_modifier = 1.0
    elif bearish_count >= 3:
        # 3+ bearish → RISK_OFF
        conf = 55 + bearish_count * 5
        label = RegimeLabel.RISK_OFF
        alt_modifier = 0.0
    else:
        # Mixed → TRANSITIONAL
        conf = 45 + abs(bullish_count - bearish_count) * 5
        label = RegimeLabel.TRANSITIONAL
        alt_modifier = 0.5

    conf = min(conf, 95)  # cap at 95, never 100% certain

    state = RegimeState(
        label=label,
        confidence=conf,
        evidence=evidence,
        alt_modifier=alt_modifier,
        btc_price=current_price,
        btc_trend=trend,
        btc_rsi=rsi,
    )

    logger.info(
        f"Regime: {state.label.value} ({conf}%) | "
        f"Bull:{bullish_count} Bear:{bearish_count} | "
        f"RSI:{rsi:.1f} | EMA50: {'above' if current_price > ema50 else 'below'}"
    )
    return state
