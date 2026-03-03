"""
Volume anomaly detection: RVOL spikes, accumulation patterns, pocket pivots.
Pure functions — data in, signal out. No state.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class VolumeLevel(str, Enum):
    HIGH = "HIGH"           # RVOL >300% — something significant
    ELEVATED = "ELEVATED"   # RVOL 200-300% — worth watching
    MODERATE = "MODERATE"   # RVOL 150-200% — note it
    NORMAL = "NORMAL"       # RVOL <150% — ignore


@dataclass
class VolumeSignal:
    rvol_pct: float               # current volume / avg * 100
    level: VolumeLevel
    is_ramp: bool                 # volume gradually increasing while price flat
    is_pocket_pivot: bool         # up-vol > max down-vol in last 10 candles
    avg_hourly_volume: float
    current_volume: float
    description: str


def detect_volume_anomaly(
    klines_1h: list[dict],
    avg_hourly_volume: Optional[float] = None,
) -> VolumeSignal:
    """
    Detect volume anomalies in 1H kline data.

    Args:
        klines_1h: list of 1H OHLCV dicts
        avg_hourly_volume: pre-computed 7-day hourly average (None = compute from data)

    Returns:
        VolumeSignal with RVOL and pattern flags
    """
    if not klines_1h:
        return VolumeSignal(
            rvol_pct=100.0,
            level=VolumeLevel.NORMAL,
            is_ramp=False,
            is_pocket_pivot=False,
            avg_hourly_volume=0,
            current_volume=0,
            description="No kline data",
        )

    current_vol = klines_1h[-1]["volume"]

    # Compute average from last 7 days (168 hours) if not provided
    if avg_hourly_volume is None or avg_hourly_volume <= 0:
        lookback = klines_1h[-168:-1] if len(klines_1h) > 168 else klines_1h[:-1]
        if lookback:
            avg_hourly_volume = sum(k["volume"] for k in lookback) / len(lookback)
        else:
            avg_hourly_volume = current_vol if current_vol > 0 else 1.0

    if avg_hourly_volume <= 0:
        avg_hourly_volume = 1.0

    rvol_pct = (current_vol / avg_hourly_volume) * 100

    # RVOL classification
    if rvol_pct >= 300:
        level = VolumeLevel.HIGH
    elif rvol_pct >= 200:
        level = VolumeLevel.ELEVATED
    elif rvol_pct >= 150:
        level = VolumeLevel.MODERATE
    else:
        level = VolumeLevel.NORMAL

    # Volume ramp detection: last 4 hourly volumes each larger than previous, price change < 2%
    is_ramp = False
    if len(klines_1h) >= 5:
        recent = klines_1h[-5:]
        volumes = [k["volume"] for k in recent]
        prices = [k["close"] for k in recent]
        price_range_pct = abs(prices[-1] - prices[0]) / prices[0] * 100 if prices[0] > 0 else 99

        # Volume increasing consecutively
        volumes_increasing = all(volumes[i] < volumes[i + 1] for i in range(len(volumes) - 1))
        if volumes_increasing and price_range_pct < 2.0:
            is_ramp = True

    # Pocket pivot: current up-candle volume > max down-candle volume in last 10 candles
    is_pocket_pivot = False
    if len(klines_1h) >= 11:
        current = klines_1h[-1]
        lookback_10 = klines_1h[-11:-1]
        if current["close"] > current["open"]:  # current is up-candle
            max_down_vol = max(
                (k["volume"] for k in lookback_10 if k["close"] < k["open"]),
                default=0,
            )
            if max_down_vol > 0 and current_vol > max_down_vol:
                is_pocket_pivot = True

    # Build description
    parts = [f"RVOL {rvol_pct:.0f}%"]
    if is_ramp:
        parts.append("volume ramp (accumulation pattern)")
    if is_pocket_pivot:
        parts.append("pocket pivot")
    description = " | ".join(parts)

    return VolumeSignal(
        rvol_pct=rvol_pct,
        level=level,
        is_ramp=is_ramp,
        is_pocket_pivot=is_pocket_pivot,
        avg_hourly_volume=avg_hourly_volume,
        current_volume=current_vol,
        description=description,
    )


def compute_volume_averages(klines_1h: list[dict]) -> dict:
    """
    Pre-compute volume averages for screener use (stored in cache).
    Returns dict with avg_hourly and avg_daily.
    """
    if not klines_1h:
        return {"avg_hourly": 0.0, "avg_daily": 0.0}

    volumes = [k["volume"] for k in klines_1h]
    avg_hourly = sum(volumes) / len(volumes) if volumes else 0.0
    # Daily = sum of 24 hourly candles average
    if len(klines_1h) >= 24:
        daily_sums = [
            sum(volumes[i : i + 24]) for i in range(0, len(volumes) - 24, 24)
        ]
        avg_daily = sum(daily_sums) / len(daily_sums) if daily_sums else avg_hourly * 24
    else:
        avg_daily = avg_hourly * 24

    return {"avg_hourly": avg_hourly, "avg_daily": avg_daily}
