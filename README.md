# Vault Radar v3

Real-time crypto market scanner that monitors all Binance spot pairs, detects high-probability trade setups, and surfaces them through a slick web dashboard — with one-click Claude AI analysis.

## What it does

- **Scans 190+ Binance USDT pairs** every 5 minutes using only public REST endpoints (no API key required)
- **BTC regime detection** — classifies market as RISK_ON / TRANSITIONAL / RISK_OFF and suppresses alt signals when appropriate
- **Fast screener** — reduces 190+ pairs to ≤20 candidates in <1s using volume spikes, momentum, and BTC divergence
- **Deep analysis** — detects Order Blocks, Fair Value Gaps, BOS/CHoCH structure, RSI divergence, EMA alignment
- **Confidence scoring** — transparent 5-component score: Structure/25 + Level/25 + Momentum/20 + Volume/15 + Regime/15
- **Web dashboard** — dark minimal UI with real-time SSE updates, browser notifications, and "Analyze with Claude" button

## Dashboard

![Vault Radar dashboard](https://i.imgur.com/placeholder.png)

Open **http://127.0.0.1:5001** after starting the app.

## Quick start

```bash
# 1. Clone
git clone https://github.com/Dalee-arch/vault-radar.git
cd vault-radar

# 2. Create virtual environment
python3 -m venv .venv
source .venv/bin/activate        # Linux/Mac
# .venv\Scripts\activate         # Windows

# 3. Install dependencies
pip install -r requirements.txt

# 4. Run
python main.py
```

Then open **http://127.0.0.1:5001** in your browser.

## Features

### BTC Regime (macro filter)
| Label | Meaning | Alt modifier |
|---|---|---|
| RISK_ON | Bull market confirmed | 1.0× confidence |
| TRANSITIONAL | Mixed signals | 0.5× confidence |
| RISK_OFF | Bear / crash | 0.0× (all alts suppressed) |

### Setup detection
- **Order Block Retest** — last opposing candle before strong displacement
- **Fair Value Gap** — unfilled 3-candle imbalance
- **BOS / CHoCH** — Break of Structure and Change of Character
- **RSI Divergence** — bullish/bearish divergence at key levels
- **EMA alignment** — 9/21/50 confluence

### "Analyze with Claude" button
Clicking it:
1. Builds a structured prompt with all setup details (levels, evidence, R:R, score breakdown)
2. Copies it to your clipboard
3. Opens `claude.ai/new` in a new tab — just paste and ask

### Browser notifications
Grants OS-level notifications for every new SETUP-tier alert — works even when the tab is in the background.

## Configuration

Edit `config.yaml` to customize:

```yaml
scan_interval_minutes: 5       # how often to scan
regime_check_minutes: 15       # how often to re-check BTC regime

watchlist:                     # always analyzed, always pass screener
  - BTCUSDT
  - ETHUSDT
  - SOLUSDT
  # ...

screening:
  min_24h_volume_usd: 1000000  # ignore pairs below $1M daily volume
  momentum_threshold_pct: 3.0  # 24h price move threshold
  volume_anomaly_multiplier: 2.0

analysis:
  min_setup_confidence: 55     # minimum score to surface a setup
  max_setups_per_scan: 5       # cap on concurrent active setups
  same_symbol_cooldown_hours: 4
```

## Architecture

```
main.py                 ← orchestrator (asyncio scan loop)
├── data/
│   ├── binance.py      ← async Binance public REST client (rate-limited)
│   ├── universe.py     ← market universe discovery + tiering (A/B/C)
│   └── cache.py        ← SQLite kline cache with TTL
├── engine/
│   ├── regime.py       ← BTC 5-factor regime detection
│   ├── screener.py     ← fast pre-filter (bulk ticker data only)
│   ├── analyzer.py     ← deep analysis combining all setup modules
│   └── scorer.py       ← ranking, dedup, cooldown, lifecycle tracking
├── setups/
│   ├── structure.py    ← BOS/CHoCH swing detection
│   ├── levels.py       ← Order Blocks, FVGs, equal highs/lows
│   ├── momentum.py     ← RSI, EMA alignment, volume bias
│   ├── volume_anomaly.py ← RVOL, pocket pivot, volume ramp
│   └── divergence.py   ← BTC decorrelation analysis
├── output/
│   ├── web_ui.py       ← Flask + SSE dashboard (this is the UI)
│   └── alerts.py       ← desktop notifications
├── db/
│   └── store.py        ← SQLite signal persistence + history
└── intel/
    ├── ct_monitor.py   ← CoinGecko trending + RSS (optional)
    └── narrative.py    ← sector tagging
```

## Requirements

- Python 3.11+
- No API keys needed — uses Binance public endpoints only
- All indicators implemented in pure Python (no TA-Lib dependency)

## Running tests

```bash
python -m pytest tests/ -v
```

## Notes

- The app uses Binance **public** REST API only — no account, no keys, no trading
- Rate limiting is enforced at 800 weight/min (67% of the 1200 hard limit) with exponential backoff
- Signals are stored locally in SQLite with 4-hour auto-expiry
- RISK_OFF regime fully suppresses all altcoin setups regardless of their individual score
