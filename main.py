"""
Vault Radar v3 — Main Entry Point

Orchestrates the full scan cycle:
1. BTC regime detection (FIRST)
2. Universe discovery
3. Fast screening
4. Deep analysis (parallel)
5. Scoring + dedup
6. Terminal output + alerts

Run: python main.py
Stop: Ctrl+C or press 'q' in the dashboard
"""

import asyncio
import logging
import signal
import sys
import time
from pathlib import Path
from typing import Optional

import yaml

from data.binance import BinancePublic
from data.universe import build_universe, Universe
from data.cache import KlineCache
from engine.regime import detect_regime, RegimeState, RegimeLabel
from engine.screener import FastScreener
from engine.analyzer import DeepAnalyzer, AnalysisResult
from engine.scorer import SetupScorer
from db.store import SignalStore
from output.web_ui import WebUIDashboard as VaultRadarDashboard
from output.alerts import AlertManager
from output.notion import send_to_notion_or_clipboard
from intel.ct_monitor import CTMonitor
from intel.narrative import tag_narrative, get_sector

logger = logging.getLogger(__name__)


def setup_logging(config: dict):
    level = getattr(logging, config.get("level", "INFO").upper(), logging.INFO)
    log_file = config.get("file", "vault_radar.log")

    handlers = [
        logging.StreamHandler(sys.stderr),
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    # Silence noisy libraries
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)


def load_config(path: str = "config.yaml") -> dict:
    with open(path, "r") as f:
        return yaml.safe_load(f)


class VaultRadar:
    """Main orchestrator — runs the scan loop and manages state."""

    def __init__(self, config: dict):
        self.cfg = config
        self.watchlist: list[str] = config.get("watchlist", [])
        self.scan_interval = config.get("scan_interval_minutes", 5) * 60
        self.regime_interval = config.get("regime_check_minutes", 15) * 60
        self.universe_interval = config.get("universe_refresh_hours", 1) * 3600

        self._running = False
        self._universe: Optional[Universe] = None
        self._regime: Optional[RegimeState] = None
        self._last_regime_check = 0.0
        self._last_universe_refresh = 0.0
        self._active_setups = []
        self._recent_alerts = []

        # Components
        self.binance = BinancePublic()
        self.cache = KlineCache()
        self.store = SignalStore()
        self.screener = FastScreener(
            config=config.get("screening", {}),
        )
        self.analyzer = DeepAnalyzer(
            config=config.get("analysis", {}),
            min_setup_confidence=config.get("analysis", {}).get("min_setup_confidence", 55),
        )
        self.scorer = SetupScorer(config=config.get("analysis", {}))
        self.alert_mgr = AlertManager(config=config.get("notifications", {}))
        self.ct_monitor = CTMonitor(config=config.get("ct_monitor", {}))
        self.dashboard = VaultRadarDashboard(
            on_rescan=self._force_rescan,
            on_dismiss=self._dismiss_setup,
            on_notion=self._send_to_notion,
            on_quit=self._shutdown,
        )

    async def init(self):
        """Initialize all persistent components."""
        await self.cache.init()
        await self.store.init()
        logger.info("Vault Radar v3 initialized")

    async def close(self):
        """Graceful shutdown — save state before exit."""
        logger.info("Shutting down gracefully...")
        await self.cache.close()
        await self.store.close()

    # --- Scan cycle ---

    async def run_scan(self) -> dict:
        """
        One full scan cycle. Returns stats dict.
        This is the core loop body.
        """
        start = time.time()
        errors = []

        self.dashboard.update_state(is_scanning=True)

        async with self.binance:
            try:
                stats = await self._do_scan()
            except Exception as e:
                logger.error(f"Scan failed: {e}", exc_info=True)
                errors.append(str(e))
                stats = {"pairs_scanned": 0, "pairs_screened": 0, "setups_found": 0}
            finally:
                self.dashboard.update_state(is_scanning=False)

        duration = time.time() - start
        stats["duration"] = duration
        stats["errors"] = errors

        # Log scan
        try:
            await self.store.log_scan(
                duration=duration,
                pairs_scanned=stats.get("pairs_scanned", 0),
                pairs_screened=stats.get("pairs_screened", 0),
                setups_found=stats.get("setups_found", 0),
                regime_label=self._regime.label.value if self._regime else "UNKNOWN",
                regime_confidence=self._regime.confidence if self._regime else 0,
                api_weight_used=self.binance.weight_used,
                errors=errors,
            )
        except Exception as e:
            logger.warning(f"Failed to log scan: {e}")

        logger.info(
            f"Scan complete in {duration:.1f}s | "
            f"{stats.get('pairs_scanned', 0)} pairs | "
            f"{stats.get('setups_found', 0)} setups | "
            f"weight: {self.binance.weight_used}/800"
        )
        return stats

    async def _do_scan(self) -> dict:
        """Inner scan logic — runs within BinancePublic context."""
        # 1. Fetch all tickers (one API call, weight=40)
        all_tickers = await self.binance.get_all_tickers()
        ticker_map = {t["symbol"]: t for t in all_tickers}
        btc_ticker = ticker_map.get("BTCUSDT")

        # 2. Refresh universe if needed
        if (
            self._universe is None
            or time.time() - self._last_universe_refresh > self.universe_interval
        ):
            self._universe = build_universe(
                all_tickers,
                self.watchlist,
                min_volume_usd=self.cfg.get("screening", {}).get("min_24h_volume_usd", 1_000_000),
            )
            self._last_universe_refresh = time.time()

        # 3. BTC regime check (every 15 min or first run)
        if (
            self._regime is None
            or time.time() - self._last_regime_check > self.regime_interval
        ):
            await self._update_regime()

        if self._regime is None:
            logger.error("Regime detection failed — skipping scan")
            return {"pairs_scanned": 0, "pairs_screened": 0, "setups_found": 0}

        # Update dashboard with regime and BTC data
        btc_change = float(btc_ticker.get("priceChangePercent", 0)) if btc_ticker else 0
        btc_price = float(btc_ticker.get("lastPrice", 0)) if btc_ticker else 0
        self.dashboard.update_state(
            regime_label=self._regime.label.value,
            regime_confidence=self._regime.confidence,
            btc_price=btc_price,
            btc_change_pct=btc_change,
        )

        # 4. CT Monitor update (if enabled and due)
        if self.ct_monitor.enabled and self.ct_monitor.should_update():
            async with self.ct_monitor:
                await self.ct_monitor.update()

        # 5. Fast screening
        screen_results = self.screener.screen(
            universe=self._universe,
            ticker_map=ticker_map,
            btc_ticker=btc_ticker,
            watchlist=self.watchlist,
        )
        screened_symbols = [r.symbol for r in screen_results if r.passed]

        # 6. Deep analysis (parallel, with rate limiting)
        analysis_results = await self._run_deep_analysis(screened_symbols)

        # 7. Score and rank
        setups, watches = self.scorer.score_and_rank(
            analysis_results=analysis_results,
            regime=self._regime,
        )

        # 8. Apply CT boost
        for setup in setups:
            boost = self.ct_monitor.boost_for_symbol(setup.symbol)
            if boost > 0:
                setup.confidence = min(setup.confidence + boost, 100)
                setup.evidence.append(f"CT boost: {self.ct_monitor.get_narrative(setup.symbol)}")

        # 9. Persist and alert
        for setup in setups:
            try:
                signal_id = await self.store.save_signal(setup, self._regime)
                setup.age_minutes = 0  # just created
            except Exception as e:
                logger.warning(f"Failed to save signal {setup.symbol}: {e}")

            # Desktop notification for SETUP tier
            if setup.tier == "SETUP":
                await self.alert_mgr.send_setup_alert(setup)

        # 10. Expire old signals
        expiry_hours = self.cfg.get("analysis", {}).get("setup_expiry_hours", 4)
        await self.store.expire_old_signals(expiry_hours)

        # 11. Check triggered status
        current_prices = {t["symbol"]: float(t.get("lastPrice", 0)) for t in all_tickers}
        triggered = self.scorer.check_triggered(self._active_setups, current_prices)
        for sym in triggered:
            # Find signal_id from recent alerts
            recents = await self.store.get_recent_signals(sym, hours=expiry_hours)
            for r in recents:
                if r["status"] == "ACTIVE":
                    await self.store.update_status(r["signal_id"], "TRIGGERED")

        self._active_setups = setups

        # 12. Build watchlist display data
        watchlist_data = self._build_watchlist_display(
            setups, analysis_results, ticker_map
        )

        # 13. Fetch recent alerts for history panel
        recent_alerts = await self.store.get_active_signals()
        all_recent = await self._get_all_recent_alerts()

        # 14. Update dashboard
        alerts_today = await self.store.count_alerts_today()
        self.dashboard.update_state(
            setups=setups,
            watches=watches[:3],  # top 3 watches
            watchlist_data=watchlist_data,
            recent_alerts=all_recent[:5],
            scan_stats={
                "pairs_scanned": len(self._universe.pairs),
                "pairs_screened": len(screened_symbols),
                "setups_found": len(setups),
                "duration": 0,  # updated after
                "alerts_today": alerts_today,
            },
            last_scan_time=time.time(),
            next_scan_time=time.time() + self.scan_interval,
            api_weight_used=self.binance.weight_used,
        )

        return {
            "pairs_scanned": len(self._universe.pairs),
            "pairs_screened": len(screened_symbols),
            "setups_found": len(setups),
        }

    async def _update_regime(self):
        """Fetch BTC klines and detect regime."""
        try:
            btc_4h = await self.cache.get_or_fetch_klines(
                "BTCUSDT", "4h",
                lambda: self.binance.get_klines("BTCUSDT", "4h", limit=300),
            )
            btc_1d = await self.cache.get_or_fetch_klines(
                "BTCUSDT", "1d",
                lambda: self.binance.get_klines("BTCUSDT", "1d", limit=250),
            )
            self._regime = detect_regime(btc_4h, btc_1d)
            self._last_regime_check = time.time()

            # Warn on regime change
            if hasattr(self, "_last_regime_label"):
                if self._last_regime_label != self._regime.label.value:
                    logger.warning(
                        f"REGIME CHANGE: {self._last_regime_label} → {self._regime.label.value}"
                    )
                    if self._regime.is_risk_off:
                        await self.alert_mgr.send_regime_warning(
                            self._regime.label.value,
                            "RISK OFF: All alt signals suppressed. Capital protection mode.",
                        )
            self._last_regime_label = self._regime.label.value

        except Exception as e:
            logger.error(f"Regime update failed: {e}")
            if self._regime is None:
                # Default to transitional if first run fails
                from engine.regime import RegimeState, RegimeLabel
                self._regime = RegimeState(
                    label=RegimeLabel.TRANSITIONAL,
                    confidence=40,
                    evidence=["Regime detection failed — defaulting to TRANSITIONAL"],
                    alt_modifier=0.5,
                )

    async def _run_deep_analysis(self, symbols: list[str]) -> list[AnalysisResult]:
        """Run deep analysis on screened candidates in parallel."""
        # Fetch BTC 1H for divergence checks
        btc_1h = await self.cache.get_or_fetch_klines(
            "BTCUSDT", "1h",
            lambda: self.binance.get_klines("BTCUSDT", "1h", limit=168),
        )

        # Fetch klines for all candidates (4H + 1H) in parallel
        # Limit concurrency to avoid rate limit issues
        sem = asyncio.Semaphore(10)
        tasks_4h = {}
        tasks_1h = {}

        async def fetch_symbol(symbol: str):
            async with sem:
                klines_4h = await self.cache.get_or_fetch_klines(
                    symbol, "4h",
                    lambda sym=symbol: self.binance.get_klines(sym, "4h", limit=200),
                )
                klines_1h = await self.cache.get_or_fetch_klines(
                    symbol, "1h",
                    lambda sym=symbol: self.binance.get_klines(sym, "1h", limit=168),
                )
                tasks_4h[symbol] = klines_4h
                tasks_1h[symbol] = klines_1h

        await asyncio.gather(*[fetch_symbol(s) for s in symbols], return_exceptions=True)

        # Compute volume averages from 1H data
        vol_averages = {}
        for sym in symbols:
            k1h = tasks_1h.get(sym, [])
            if k1h:
                vols = [k["volume"] for k in k1h]
                vol_averages[sym] = sum(vols) / len(vols) if vols else 0

        # Run analysis for each symbol
        results = []
        for sym in symbols:
            k4h = tasks_4h.get(sym, [])
            k1h = tasks_1h.get(sym, [])
            if not k4h:
                continue
            try:
                result = await self.analyzer.analyze(
                    symbol=sym,
                    klines_4h=k4h,
                    klines_1h=k1h,
                    klines_15m=None,  # Phase 3+ feature
                    btc_klines_1h=btc_1h,
                    regime=self._regime,
                    avg_hourly_volume=vol_averages.get(sym),
                )
                results.append(result)
            except Exception as e:
                logger.warning(f"Analysis failed for {sym}: {e}")

        return results

    def _build_watchlist_display(
        self,
        setups,
        analysis_results: list[AnalysisResult],
        ticker_map: dict,
    ) -> list[dict]:
        """Build the watchlist table data for the dashboard."""
        analysis_map = {r.symbol: r for r in analysis_results}
        setup_map = {s.symbol: s for s in setups}
        rows = []

        for symbol in self.watchlist:
            ticker = ticker_map.get(symbol, {})
            price = float(ticker.get("lastPrice", 0))
            result = analysis_map.get(symbol)

            trend = "—"
            rsi = 50.0
            rvol_pct = 100.0
            setup_tag = "—"

            if result:
                if result.structure:
                    trend = result.structure.trend.value
                if result.momentum:
                    rsi = result.momentum.rsi_4h
                if result.volume:
                    rvol_pct = result.volume.rvol_pct

            if symbol in setup_map:
                s = setup_map[symbol]
                setup_tag = f"SETUP:{s.strategy_tag[:15]}"

            rows.append({
                "symbol": symbol,
                "price": price,
                "trend": trend,
                "rsi": rsi,
                "rvol_pct": rvol_pct,
                "setup_tag": setup_tag,
            })

        return rows

    async def _get_all_recent_alerts(self) -> list[dict]:
        """Get recent alerts for history panel (active + recently expired)."""
        try:
            from db.store import SignalStore
            async with self.store._lock:
                async with self.store._db.execute(
                    """
                    SELECT signal_id, symbol, strategy_tag, confidence, status, created_at
                    FROM signals ORDER BY created_at DESC LIMIT 10
                    """,
                ) as cur:
                    rows = await cur.fetchall()
            return [
                {
                    "signal_id": r[0],
                    "symbol": r[1],
                    "strategy_tag": r[2],
                    "confidence": r[3],
                    "status": r[4],
                    "created_at": r[5],
                }
                for r in rows
            ]
        except Exception:
            return []

    # --- Keyboard handlers ---

    async def _force_rescan(self):
        logger.info("Force rescan triggered by user")
        await self.run_scan()

    async def _dismiss_setup(self, idx: int):
        setups = self._active_setups
        if 0 <= idx < len(setups):
            setup = setups[idx]
            recents = await self.store.get_recent_signals(setup.symbol, hours=4)
            for r in recents:
                if r["status"] == "ACTIVE":
                    await self.store.update_status(r["signal_id"], "DISMISSED", "user dismissed")
            self._active_setups.pop(idx)
            self.dashboard.update_state(setups=self._active_setups)
            logger.info(f"Setup dismissed: {setup.symbol}")

    async def _send_to_notion(self, setup):
        msg = send_to_notion_or_clipboard(setup, self.cfg)
        logger.info(f"Notion export: {msg}")
        # Mark in DB
        recents = await self.store.get_recent_signals(setup.symbol, hours=4)
        for r in recents:
            if r["status"] == "ACTIVE":
                await self.store.mark_notion_sent(r["signal_id"])

    async def _shutdown(self):
        logger.info("Shutdown requested by user")
        self._running = False

    # --- Main loop ---

    async def run(self):
        """Start the scan loop and dashboard concurrently."""
        self._running = True

        # Initial scan before showing dashboard
        logger.info("Running initial scan...")
        try:
            await self.run_scan()
        except Exception as e:
            logger.error(f"Initial scan failed: {e}")

        # Run dashboard and scan loop concurrently
        dashboard_task = asyncio.create_task(self.dashboard.run())
        scan_task = asyncio.create_task(self._scan_loop())

        try:
            # Wait for either to complete (dashboard exits on 'q')
            done, pending = await asyncio.wait(
                [dashboard_task, scan_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        except asyncio.CancelledError:
            pass
        finally:
            await self.close()

    async def _scan_loop(self):
        """Background scan loop — runs every scan_interval seconds."""
        while self._running:
            next_scan = time.time() + self.scan_interval
            self.dashboard.update_state(next_scan_time=next_scan)

            # Wait until next scan time
            while time.time() < next_scan and self._running:
                await asyncio.sleep(1)
                self.dashboard.update_state(next_scan_time=next_scan)

            if not self._running:
                break

            try:
                await self.run_scan()
            except Exception as e:
                logger.error(f"Scan loop error: {e}", exc_info=True)
                await asyncio.sleep(30)  # Brief pause on error


async def main():
    # Load config
    config_path = "config.yaml"
    if not Path(config_path).exists():
        print(f"Error: {config_path} not found. Run from the vault-radar directory.")
        sys.exit(1)

    config = load_config(config_path)
    setup_logging(config.get("logging", {}))

    logger.info("=" * 60)
    logger.info("VAULT RADAR v3 starting")
    logger.info("=" * 60)

    app = VaultRadar(config)
    await app.init()

    # Handle Ctrl+C gracefully
    loop = asyncio.get_event_loop()

    def handle_sigint():
        logger.info("SIGINT received, shutting down...")
        app._running = False

    loop.add_signal_handler(signal.SIGINT, handle_sigint)
    loop.add_signal_handler(signal.SIGTERM, handle_sigint)

    try:
        await app.run()
    except KeyboardInterrupt:
        await app.close()
    except Exception as e:
        logger.critical(f"Fatal error: {e}", exc_info=True)
        await app.close()
        sys.exit(1)

    logger.info("Vault Radar stopped. Good trading.")


if __name__ == "__main__":
    asyncio.run(main())
