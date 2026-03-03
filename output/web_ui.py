"""
Web UI Dashboard for Vault Radar v3.

Flask-based dark minimal dashboard with SSE real-time updates.
Drop-in replacement for output/terminal.py.

Usage: imported by main.py — starts automatically when VaultRadar runs.
Access: http://127.0.0.1:5001
"""

import asyncio
import json
import logging
import queue
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Thread-safe shared state
# ---------------------------------------------------------------------------

class WebState:
    """
    Thread-safe container shared between the asyncio scanner and Flask threads.
    The scanner calls update() from the asyncio thread; Flask reads it from
    HTTP handler threads. All mutations are guarded by a threading.Lock.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._version = 0
        self._data: dict[str, Any] = {
            "regime_label": "UNKNOWN",
            "regime_confidence": 0,
            "btc_price": 0.0,
            "btc_change_pct": 0.0,
            "setups": [],
            "watches": [],
            "watchlist_data": [],
            "recent_alerts": [],
            "scan_stats": {},
            "last_scan_time": None,
            "next_scan_time": None,
            "is_scanning": False,
            "api_weight_used": 0,
        }
        self._listeners: list[queue.Queue] = []

    def update(self, **kwargs) -> None:
        """Called from asyncio scanner thread — safe to call from any thread."""
        with self._lock:
            self._data.update(kwargs)
            self._version += 1
            payload = self._serialize()
        # Notify SSE listeners (outside lock to avoid deadlock)
        dead = []
        for q in self._listeners:
            try:
                q.put_nowait(payload)
            except Exception:
                dead.append(q)
        if dead:
            with self._lock:
                for q in dead:
                    if q in self._listeners:
                        self._listeners.remove(q)

    def snapshot(self) -> str:
        """Return current state as JSON string."""
        with self._lock:
            return self._serialize()

    def _serialize(self) -> str:
        data = dict(self._data)
        data["setups"] = [_setup_to_dict(s) for s in data.get("setups", [])]
        data["watches"] = [_analysis_to_watch_dict(s) for s in data.get("watches", [])]
        data["version"] = self._version
        return json.dumps(data, default=str)

    def add_listener(self, q: queue.Queue) -> None:
        with self._lock:
            self._listeners.append(q)

    def remove_listener(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._listeners:
                self._listeners.remove(q)


def _analysis_to_watch_dict(result) -> dict:
    """Convert AnalysisResult (watch tier) to a minimal JSON-serializable dict."""
    trend = ""
    rvol = 0.0
    rsi = 0.0
    if result.structure:
        t = getattr(result.structure, "trend", None)
        trend = t.value if hasattr(t, "value") else str(t)
    if result.volume:
        rvol = result.volume.rvol_pct
    if result.momentum:
        rsi = result.momentum.rsi_4h

    parts = []
    if trend:
        parts.append(trend)
    if rvol >= 150:
        parts.append(f"RVOL {rvol:.0f}%")
    if rsi:
        parts.append(f"RSI {rsi:.0f}")

    return {
        "symbol": result.symbol,
        "strategy_tag": " · ".join(parts) if parts else "Watching",
        "confidence": round(rvol),
        "current_price": result.current_price,
    }


def _fmt_price(n: float) -> str:
    if n <= 0:
        return "—"
    if n >= 1:
        return f"${n:.4g}"
    if n >= 0.01:
        return f"${n:.5g}"
    return f"${n:.6g}"


def _setup_to_dict(setup) -> dict:
    """Convert TradeSetup dataclass to JSON-serializable dict."""
    if setup is None:
        return {}
    targets = getattr(setup, "targets", []) or []
    targets_fmt = [_fmt_price(t) for t in targets]
    d = {
        "symbol": setup.symbol,
        "direction": setup.direction,
        "strategy_tag": setup.strategy_tag,
        "entry_zone": getattr(setup, "entry_zone", []),
        "stop_loss": getattr(setup, "stop_loss", 0),
        "stop_fmt": _fmt_price(getattr(setup, "stop_loss", 0)),
        "targets": targets,
        "targets_fmt": targets_fmt,
        "risk_reward": getattr(setup, "risk_reward", 0),
        "timeframe": getattr(setup, "timeframe", ""),
        "structure": getattr(setup, "structure", ""),
        "evidence": getattr(setup, "evidence", []),
        "why_now": getattr(setup, "why_now", ""),
        "invalidation": getattr(setup, "invalidation", ""),
        "age_minutes": getattr(setup, "age_minutes", 0),
        "confidence": getattr(setup, "confidence", 0),
        "status": getattr(setup, "status", "ACTIVE"),
        "current_price": getattr(setup, "current_price", 0),
        "tier": getattr(setup, "tier", "SETUP"),
        "entry_fmt": setup.format_entry() if hasattr(setup, "format_entry") else "—",
    }
    bd = getattr(setup, "breakdown", None)
    if bd:
        d["breakdown"] = {
            "structure": bd.structure,
            "level": bd.level,
            "momentum": bd.momentum,
            "volume": bd.volume,
            "regime": bd.regime,
            "total": bd.total,
        }
    return d


# ---------------------------------------------------------------------------
# Flask application
# ---------------------------------------------------------------------------

def _create_flask_app(state: WebState, cmd_queue: queue.Queue):
    from flask import Flask, Response, jsonify, request, stream_with_context

    app = Flask(__name__)

    # Silence Flask/Werkzeug logs
    import logging as _lg
    _lg.getLogger("werkzeug").setLevel(_lg.ERROR)

    @app.route("/")
    def index():
        return Response(_HTML_TEMPLATE, mimetype="text/html")

    @app.route("/stream")
    def stream():
        client_q: queue.Queue = queue.Queue(maxsize=50)
        state.add_listener(client_q)

        def generate():
            try:
                # Send current state immediately on connect
                yield f"data: {state.snapshot()}\n\n"
                while True:
                    try:
                        payload = client_q.get(timeout=25)
                        yield f"data: {payload}\n\n"
                    except queue.Empty:
                        # Heartbeat to keep connection alive through proxies/firewalls
                        yield ": heartbeat\n\n"
            finally:
                state.remove_listener(client_q)

        return Response(
            stream_with_context(generate()),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.route("/api/state")
    def api_state():
        return Response(state.snapshot(), mimetype="application/json")

    @app.route("/rescan", methods=["POST"])
    def rescan():
        cmd_queue.put(("rescan", None))
        return jsonify({"ok": True})

    @app.route("/dismiss/<int:idx>", methods=["POST"])
    def dismiss(idx):
        cmd_queue.put(("dismiss", idx))
        return jsonify({"ok": True})

    return app


# ---------------------------------------------------------------------------
# Dashboard class (drop-in for VaultRadarDashboard)
# ---------------------------------------------------------------------------

class WebUIDashboard:
    """
    Web UI dashboard — drop-in replacement for VaultRadarDashboard.

    Same interface:
        dashboard.update_state(**kwargs)   # called from scanner
        await dashboard.run()              # runs until quit

    Flask starts immediately in __init__ so the browser is reachable right away,
    even before the first scan completes.
    """

    def __init__(
        self,
        on_rescan=None,
        on_dismiss=None,
        on_notion=None,
        on_quit=None,
        host: str = "127.0.0.1",
        port: int = 5001,
    ):
        self._on_rescan = on_rescan
        self._on_dismiss = on_dismiss
        self._on_notion = on_notion
        self._on_quit = on_quit
        self._host = host
        self._port = port
        self._state = WebState()
        self._cmd_queue: queue.Queue = queue.Queue()
        self._running = True

        # Start Flask immediately — browser is usable before first scan
        self._start_flask()

    def _start_flask(self) -> None:
        app = _create_flask_app(self._state, self._cmd_queue)

        flask_thread = threading.Thread(
            target=lambda: app.run(
                host=self._host,
                port=self._port,
                threaded=True,
                use_reloader=False,
                debug=False,
            ),
            daemon=True,
            name="flask-web-ui",
        )
        flask_thread.start()

        url = f"http://{self._host}:{self._port}"
        # Small pause so the "Running on …" werkzeug line prints before ours
        import time as _t; _t.sleep(0.3)
        print(f"\n  Vault Radar dashboard → {url}\n")
        logger.info(f"Web UI started: {url}")

    def update_state(self, **kwargs) -> None:
        """Thread-safe state update — callable from asyncio or any thread."""
        self._state.update(**kwargs)

    async def run(self) -> None:
        """Poll for browser commands (rescan / dismiss). Flask is already running."""
        while self._running:
            await asyncio.sleep(0.3)
            while True:
                try:
                    cmd, arg = self._cmd_queue.get_nowait()
                    await self._handle_command(cmd, arg)
                except queue.Empty:
                    break

    async def _handle_command(self, cmd: str, arg) -> None:
        if cmd == "rescan" and self._on_rescan:
            try:
                await self._on_rescan()
            except Exception as e:
                logger.error(f"Rescan error: {e}")
        elif cmd == "dismiss" and self._on_dismiss:
            try:
                await self._on_dismiss(arg)
            except Exception as e:
                logger.error(f"Dismiss error: {e}")


# ---------------------------------------------------------------------------
# HTML / CSS / JS template (inline — no external files needed)
# ---------------------------------------------------------------------------

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Vault Radar</title>
<style>
:root {
  --bg:       #08080f;
  --surface:  #0f0f1a;
  --surface2: #16162a;
  --border:   #252540;
  --text:     #d8d8f0;
  --muted:    #5a5a90;
  --green:    #00d68f;
  --red:      #ff4757;
  --amber:    #ffb300;
  --blue:     #3d84ff;
  --purple:   #7c5cbf;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
html, body { height: 100%; }
body {
  font-family: 'SF Mono','Fira Code','Consolas',monospace;
  background: var(--bg);
  color: var(--text);
  font-size: 13px;
  overflow: hidden;
}

/* ---- Header ---- */
.hdr {
  display: flex; align-items: center; justify-content: space-between;
  padding: 10px 22px;
  border-bottom: 1px solid var(--border);
  background: var(--surface);
  height: 52px;
}
.logo { font-size: 16px; font-weight: 800; letter-spacing: 3px; color: var(--purple); }
.logo span { color: var(--text); }
.subtitle { font-size: 10px; color: var(--muted); letter-spacing: 1px; margin-top: 1px; }
.hdr-right { display: flex; align-items: center; gap: 28px; }
.hdr-stat { display: flex; flex-direction: column; align-items: flex-end; }
.hdr-stat-lbl { font-size: 9px; color: var(--muted); text-transform: uppercase; letter-spacing: 1px; }
.hdr-stat-val { font-size: 14px; font-weight: 700; }

.regime-pill {
  padding: 4px 12px; border-radius: 100px;
  font-size: 11px; font-weight: 700; letter-spacing: 1px;
}
.regime-risk_on, .regime-risk-on {
  background: rgba(0,214,143,.12); color: var(--green);
  border: 1px solid rgba(0,214,143,.3);
}
.regime-transitional {
  background: rgba(255,179,0,.12); color: var(--amber);
  border: 1px solid rgba(255,179,0,.3);
}
.regime-risk_off, .regime-risk-off {
  background: rgba(255,71,87,.12); color: var(--red);
  border: 1px solid rgba(255,71,87,.3);
}
.regime-unknown {
  background: rgba(90,90,144,.12); color: var(--muted);
  border: 1px solid var(--border);
}

/* ---- Layout ---- */
.layout {
  display: grid;
  grid-template-columns: 1fr 300px;
  height: calc(100vh - 52px);
}
.main { overflow-y: auto; padding: 18px 22px; }
.sidebar {
  border-left: 1px solid var(--border);
  overflow-y: auto;
  display: flex; flex-direction: column;
}

/* ---- Section header ---- */
.sec-hdr {
  font-size: 9px; text-transform: uppercase; letter-spacing: 2px;
  color: var(--muted); margin-bottom: 12px;
  padding-bottom: 7px; border-bottom: 1px solid var(--border);
  display: flex; justify-content: space-between; align-items: center;
}

/* ---- Setup card ---- */
.card {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 8px; padding: 16px; margin-bottom: 10px;
  transition: border-color .2s;
  position: relative;
}
.card:hover { border-color: var(--purple); }
.card.long  { border-left: 3px solid var(--green); }
.card.short { border-left: 3px solid var(--red); }

.card-top { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 10px; }
.sym { font-size: 20px; font-weight: 800; }
.dir-badge {
  font-size: 10px; font-weight: 700; padding: 2px 8px; border-radius: 3px;
}
.dir-long  { background: rgba(0,214,143,.12); color: var(--green); }
.dir-short { background: rgba(255,71,87,.12);  color: var(--red); }
.tier-badge {
  font-size: 9px; padding: 1px 5px; border-radius: 2px;
  background: rgba(124,92,191,.15); color: var(--purple);
  border: 1px solid rgba(124,92,191,.3);
}
.strat { font-size: 11px; color: var(--muted); margin-top: 3px; }
.conf-big { font-size: 24px; font-weight: 800; }
.conf-sub { font-size: 10px; color: var(--muted); }
.rr { font-size: 11px; color: var(--blue); }

/* Progress bar */
.pbar { height: 3px; background: var(--border); border-radius: 2px; margin: 8px 0; overflow: hidden; }
.pfill { height: 100%; border-radius: 2px; transition: width .5s ease; }
.pfill.hi  { background: var(--green); }
.pfill.med { background: var(--amber); }
.pfill.lo  { background: var(--muted); }

/* Score breakdown mini bar */
.breakdown { display: flex; gap: 2px; margin-bottom: 10px; }
.bseg { height: 3px; border-radius: 1px; }

/* Levels grid */
.levels { display: grid; grid-template-columns: repeat(3,1fr); gap: 8px; margin: 10px 0; }
.lv-label { font-size: 9px; color: var(--muted); text-transform: uppercase; letter-spacing: 1px; }
.lv-val { font-size: 13px; font-weight: 700; margin-top: 2px; }
.lv-entry { color: var(--blue); }
.lv-stop  { color: var(--red); }
.lv-tgt   { color: var(--green); }

/* Evidence tags */
.tags { display: flex; flex-wrap: wrap; gap: 4px; margin: 8px 0; }
.tag {
  font-size: 10px; padding: 2px 6px;
  background: var(--surface2); border: 1px solid var(--border);
  border-radius: 3px; color: var(--muted);
}
.why { font-size: 11px; color: var(--muted); margin-top: 5px; font-style: italic; }

/* Actions */
.actions { display: flex; gap: 8px; margin-top: 12px; }
.btn {
  border: none; border-radius: 5px; cursor: pointer;
  font-family: inherit; font-size: 12px; font-weight: 600;
  padding: 8px 14px; transition: all .15s;
}
.btn-claude {
  flex: 1;
  background: linear-gradient(135deg, var(--purple) 0%, #4f3080 100%);
  color: #fff;
}
.btn-claude:hover { filter: brightness(1.15); transform: translateY(-1px); }
.btn-dismiss {
  background: transparent; border: 1px solid var(--border); color: var(--muted);
}
.btn-dismiss:hover { border-color: var(--red); color: var(--red); }

/* ---- Empty state ---- */
.empty {
  text-align: center; color: var(--muted); padding: 36px 0; font-size: 12px;
}

/* ---- Scanning dot ---- */
.dot {
  width: 6px; height: 6px; border-radius: 50%;
  background: var(--amber); display: inline-block;
  animation: blink 1s infinite;
}
@keyframes blink { 0%,100%{opacity:1} 50%{opacity:.2} }

/* ---- Sidebar panels ---- */
.panel { padding: 14px 16px; border-bottom: 1px solid var(--border); }
.panel:last-child { border-bottom: none; }

/* Scan stats */
.stats-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
.stat-box { background: var(--surface2); border-radius: 5px; padding: 8px 10px; }
.stat-num { font-size: 20px; font-weight: 800; }
.stat-lbl { font-size: 9px; color: var(--muted); text-transform: uppercase; letter-spacing: 1px; }

/* Watch list */
.watch-row {
  display: flex; justify-content: space-between; align-items: center;
  padding: 6px 0; border-bottom: 1px solid var(--border);
}
.watch-row:last-child { border-bottom: none; }
.watch-sym { font-weight: 700; font-size: 12px; }
.watch-sub { font-size: 10px; color: var(--muted); }
.watch-conf { color: var(--amber); font-size: 12px; font-weight: 700; }

/* Alert history */
.alert-row {
  display: flex; justify-content: space-between; align-items: center;
  padding: 5px 0; border-bottom: 1px solid var(--border); font-size: 11px;
}
.alert-row:last-child { border-bottom: none; }
.s-active    { color: var(--green); }
.s-triggered { color: var(--blue); }
.s-expired   { color: var(--muted); }
.s-dismissed { color: var(--muted); }

/* Watchlist table */
.wlt { width: 100%; border-collapse: collapse; margin-top: 4px; }
.wlt th {
  font-size: 9px; text-transform: uppercase; letter-spacing: 1px;
  color: var(--muted); padding: 6px 6px; text-align: left;
  border-bottom: 1px solid var(--border);
}
.wlt td { padding: 7px 6px; border-bottom: 1px solid rgba(37,37,64,.5); }
.wlt tr:hover td { background: var(--surface2); }

/* Action bar */
.action-bar {
  padding: 12px 14px; border-top: 1px solid var(--border);
  background: var(--surface); display: flex; gap: 8px;
  margin-top: auto;
}
.btn-rescan {
  flex: 1; background: transparent; border: 1px solid var(--border);
  color: var(--muted); padding: 8px;
}
.btn-rescan:hover { border-color: var(--purple); color: var(--purple); }

/* Toast */
.toast {
  position: fixed; bottom: 22px; right: 22px;
  background: var(--surface2); border: 1px solid var(--green); color: var(--green);
  padding: 10px 18px; border-radius: 6px; font-size: 12px;
  z-index: 999; opacity: 0; transform: translateY(8px);
  transition: all .25s ease; pointer-events: none;
}
.toast.show { opacity: 1; transform: translateY(0); }
.toast.info { border-color: var(--blue); color: var(--blue); }

/* Next scan */
.next-scan { font-size: 10px; color: var(--muted); margin-top: 2px; }

/* Scrollbar */
::-webkit-scrollbar { width: 3px; }
::-webkit-scrollbar-track { background: var(--bg); }
::-webkit-scrollbar-thumb { background: var(--border); border-radius: 2px; }
</style>
</head>
<body>

<!-- Header -->
<div class="hdr">
  <div>
    <div class="logo">VAULT<span> RADAR</span></div>
    <div class="next-scan" id="next-scan">Initializing...</div>
  </div>
  <div class="hdr-right">
    <div class="hdr-stat">
      <span class="hdr-stat-lbl">BTC</span>
      <span class="hdr-stat-val" id="btc-price">—</span>
    </div>
    <div class="hdr-stat">
      <span class="hdr-stat-lbl">24h</span>
      <span class="hdr-stat-val" id="btc-chg">—</span>
    </div>
    <div class="hdr-stat">
      <span class="hdr-stat-lbl">API Weight</span>
      <span class="hdr-stat-val" id="api-wt">—/800</span>
    </div>
    <div id="regime-pill" class="regime-pill regime-unknown">—</div>
  </div>
</div>

<!-- Main layout -->
<div class="layout">

  <!-- Left: setups + watchlist -->
  <div class="main">
    <div class="sec-hdr" style="margin-bottom:16px">
      <span>
        <span id="setup-count">0</span> Active Setups
        <span id="scan-dot" style="display:none">&nbsp;<span class="dot"></span> Scanning</span>
      </span>
    </div>

    <div id="setups"></div>

    <div style="margin-top:22px">
      <div class="sec-hdr">Watchlist</div>
      <table class="wlt">
        <thead>
          <tr>
            <th>Symbol</th><th>Price</th><th>Trend</th>
            <th>RSI</th><th>RVOL</th><th>Setup</th>
          </tr>
        </thead>
        <tbody id="wl-body"><tr><td colspan="6" class="empty">Loading...</td></tr></tbody>
      </table>
    </div>
  </div>

  <!-- Right: sidebar -->
  <div class="sidebar">

    <div class="panel">
      <div class="sec-hdr">Scan Stats</div>
      <div class="stats-grid">
        <div class="stat-box"><div class="stat-num" id="st-pairs">—</div><div class="stat-lbl">Pairs</div></div>
        <div class="stat-box"><div class="stat-num" id="st-scr">—</div><div class="stat-lbl">Screened</div></div>
        <div class="stat-box"><div class="stat-num" id="st-set">—</div><div class="stat-lbl">Setups</div></div>
        <div class="stat-box"><div class="stat-num" id="st-today">—</div><div class="stat-lbl">Today</div></div>
      </div>
    </div>

    <div class="panel">
      <div class="sec-hdr">Watch Tier</div>
      <div id="watches"><div class="empty">No watches</div></div>
    </div>

    <div class="panel">
      <div class="sec-hdr">Alert History</div>
      <div id="history"><div class="empty">No alerts yet</div></div>
    </div>

    <div class="action-bar">
      <button class="btn btn-rescan" onclick="rescan()">&#8635; Force Rescan</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
// ── State ──────────────────────────────────────────────────────────────────
let G = {};
let seenKeys = new Set();
let notifOk = false;

// ── Notifications ──────────────────────────────────────────────────────────
if ('Notification' in window) {
  Notification.requestPermission().then(p => { notifOk = p === 'granted'; });
}
function browserNotify(title, body) {
  if (notifOk) new Notification(title, { body, tag: title });
}

// ── Toast ──────────────────────────────────────────────────────────────────
let toastTimer = null;
function toast(msg, cls = '') {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'toast show ' + cls;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 3500);
}

// ── SSE ────────────────────────────────────────────────────────────────────
const es = new EventSource('/stream');
es.onmessage = e => { try { G = JSON.parse(e.data); render(G); } catch(_) {} };
es.onerror   = () => {};  // auto-reconnects

// ── Render ─────────────────────────────────────────────────────────────────
function render(s) {
  // Header
  const price = parseFloat(s.btc_price || 0);
  document.getElementById('btc-price').textContent = price > 0 ? '$' + price.toLocaleString(undefined, {maximumFractionDigits: 0}) : '—';

  const chg = parseFloat(s.btc_change_pct || 0);
  const chgEl = document.getElementById('btc-chg');
  chgEl.textContent = (chg >= 0 ? '+' : '') + chg.toFixed(2) + '%';
  chgEl.style.color = chg >= 0 ? 'var(--green)' : 'var(--red)';

  document.getElementById('api-wt').textContent = (s.api_weight_used || 0) + '/800';

  // Regime badge
  const rl = (s.regime_label || 'UNKNOWN').toLowerCase().replace('_', '-');
  const pill = document.getElementById('regime-pill');
  pill.className = 'regime-pill regime-' + rl;
  pill.textContent = (s.regime_label || '—') + ' · ' + (s.regime_confidence || 0) + '%';

  // Scanning indicator
  document.getElementById('scan-dot').style.display = s.is_scanning ? 'inline' : 'none';

  // Stats
  const st = s.scan_stats || {};
  document.getElementById('st-pairs').textContent  = st.pairs_scanned  || 0;
  document.getElementById('st-scr').textContent    = st.pairs_screened || 0;
  document.getElementById('st-set').textContent    = st.setups_found   || 0;
  document.getElementById('st-today').textContent  = st.alerts_today   || 0;

  // Setups
  const setups = s.setups || [];
  document.getElementById('setup-count').textContent = setups.length;
  renderSetups(setups);

  // Watches + history + watchlist
  renderWatches(s.watches || []);
  renderHistory(s.recent_alerts || []);
  renderWatchlist(s.watchlist_data || []);

  // New-setup browser notifications
  for (const su of setups) {
    const k = su.symbol + ':' + su.strategy_tag;
    if (!seenKeys.has(k)) {
      seenKeys.add(k);
      if (su.tier === 'SETUP') {
        browserNotify('Vault Radar · ' + su.symbol,
          su.strategy_tag + '  |  ' + su.confidence + '/100  R:R ' + su.risk_reward + ':1');
      }
    }
  }
}

// ── Setups ─────────────────────────────────────────────────────────────────
function renderSetups(setups) {
  const el = document.getElementById('setups');
  if (!setups.length) {
    el.innerHTML = '<div class="empty">No active setups — market is quiet or regime is RISK OFF.</div>';
    return;
  }
  el.innerHTML = setups.map(setupCard).join('');
}

function setupCard(s, idx) {
  const dir   = (s.direction === 'LONG') ? 'long' : 'short';
  const dirCls = (s.direction === 'LONG') ? 'dir-long' : 'dir-short';
  const pfCls  = s.confidence >= 75 ? 'hi' : s.confidence >= 65 ? 'med' : 'lo';
  const tgts   = (s.targets_fmt || []).join(' / ') || '—';
  const evTags = (s.evidence || []).slice(0, 5).map(e =>
    `<span class="tag">${escHtml(e)}</span>`).join('');
  const bd = s.breakdown ? breakdownBar(s.breakdown) : '';

  return `<div class="card ${dir}">
  <div class="card-top">
    <div>
      <div style="display:flex;align-items:center;gap:7px">
        <span class="sym">${s.symbol}</span>
        <span class="dir-badge ${dirCls}">${s.direction}</span>
        <span class="tier-badge">${s.tier}</span>
      </div>
      <div class="strat">${escHtml(s.strategy_tag)} · ${s.timeframe}</div>
    </div>
    <div style="text-align:right">
      <div><span class="conf-big">${s.confidence}</span><span class="conf-sub">/100</span></div>
      <div class="rr">R:R&nbsp;${s.risk_reward}:1</div>
    </div>
  </div>

  <div class="pbar"><div class="pfill ${pfCls}" style="width:${s.confidence}%"></div></div>
  ${bd}

  <div class="levels">
    <div><div class="lv-label">Entry</div><div class="lv-val lv-entry">${s.entry_fmt || '—'}</div></div>
    <div><div class="lv-label">Stop</div><div class="lv-val lv-stop">${s.stop_fmt || '—'}</div></div>
    <div><div class="lv-label">T1 / T2 / T3</div><div class="lv-val lv-tgt">${tgts}</div></div>
  </div>

  ${evTags ? `<div class="tags">${evTags}</div>` : ''}
  ${s.why_now ? `<div class="why">${escHtml(s.why_now)}</div>` : ''}

  <div class="actions">
    <button class="btn btn-claude" onclick="analyzeWithClaude(${idx})">Analyze with Claude ✦</button>
    <button class="btn btn-dismiss" onclick="dismiss(${idx})">Dismiss</button>
  </div>
</div>`;
}

function breakdownBar(bd) {
  const segs = [
    { k:'structure', max:25, c:'#7c5cbf' },
    { k:'level',     max:25, c:'#3d84ff' },
    { k:'momentum',  max:20, c:'#00d68f' },
    { k:'volume',    max:15, c:'#ffb300' },
    { k:'regime',    max:15, c:'#ff4757' },
  ];
  return '<div class="breakdown">' + segs.map(sg => {
    const pct = (bd[sg.k] || 0) / sg.max;
    return `<div class="bseg" title="${sg.k}: ${bd[sg.k]}/${sg.max}"
      style="flex:${sg.max};background:${sg.c};opacity:${(0.2 + pct * 0.8).toFixed(2)}"></div>`;
  }).join('') + '</div>';
}

// ── Watches ────────────────────────────────────────────────────────────────
function renderWatches(watches) {
  const el = document.getElementById('watches');
  if (!watches.length) { el.innerHTML = '<div class="empty">No watches</div>'; return; }
  el.innerHTML = watches.map(w => `
    <div class="watch-row">
      <div>
        <div class="watch-sym">${w.symbol}</div>
        <div class="watch-sub">${escHtml(w.strategy_tag || '')}</div>
      </div>
      <span class="watch-conf">${w.confidence}%</span>
    </div>`).join('');
}

// ── History ────────────────────────────────────────────────────────────────
function renderHistory(alerts) {
  const el = document.getElementById('history');
  if (!alerts || !alerts.length) { el.innerHTML = '<div class="empty">No alerts yet</div>'; return; }
  el.innerHTML = alerts.map(a => {
    const sc = 's-' + (a.status || 'active').toLowerCase();
    return `<div class="alert-row">
      <div><b>${a.symbol}</b> <span style="color:var(--muted)">· ${escHtml(a.strategy_tag || '')}</span></div>
      <span class="${sc}">${a.status}</span>
    </div>`;
  }).join('');
}

// ── Watchlist table ────────────────────────────────────────────────────────
function renderWatchlist(data) {
  const tb = document.getElementById('wl-body');
  if (!data || !data.length) {
    tb.innerHTML = '<tr><td colspan="6" class="empty">No watchlist data</td></tr>';
    return;
  }
  tb.innerHTML = data.map(r => {
    const tC = r.trend === 'BULLISH' ? 'var(--green)' : r.trend === 'BEARISH' ? 'var(--red)' : 'var(--muted)';
    const rC = r.rsi > 70 ? 'var(--red)' : r.rsi < 30 ? 'var(--green)' : 'var(--text)';
    const vC = r.rvol_pct > 200 ? 'var(--green)' : r.rvol_pct > 150 ? 'var(--amber)' : 'var(--text)';
    return `<tr>
      <td style="font-weight:700">${r.symbol}</td>
      <td>${fmtP(r.price)}</td>
      <td style="color:${tC}">${r.trend || '—'}</td>
      <td style="color:${rC}">${(r.rsi || 0).toFixed(1)}</td>
      <td style="color:${vC}">${Math.round(r.rvol_pct || 0)}%</td>
      <td style="color:var(--amber);font-size:11px">${escHtml(r.setup_tag || '—')}</td>
    </tr>`;
  }).join('');
}

// ── Claude prompt builder ──────────────────────────────────────────────────
function analyzeWithClaude(idx) {
  const setups = G.setups || [];
  if (idx >= setups.length) return;
  const s = setups[idx];

  const ev = (s.evidence || []).map(e => '• ' + e).join('\\n');
  const tgts = s.targets_fmt || [];
  const bd = s.breakdown
    ? `Score breakdown: Structure ${s.breakdown.structure}/25 | Level ${s.breakdown.level}/25 | Momentum ${s.breakdown.momentum}/20 | Volume ${s.breakdown.volume}/15 | Regime ${s.breakdown.regime}/15`
    : '';

  const prompt = `Analyze this crypto trade setup detected by Vault Radar:

**${s.symbol} | ${s.direction} | ${s.timeframe}**
Strategy: ${s.strategy_tag}
Confidence: ${s.confidence}/100   R:R: ${s.risk_reward}:1
Structure: ${s.structure || '—'}

**Levels:**
Entry zone: ${s.entry_fmt || '—'}
Stop loss:  ${s.stop_fmt || '—'}
Targets:    T1 ${tgts[0] || '—'} / T2 ${tgts[1] || '—'} / T3 ${tgts[2] || '—'}

**Evidence:**
${ev || 'No evidence listed'}

${s.why_now  ? 'Why now: '     + s.why_now      : ''}
${s.invalidation ? 'Invalidation: ' + s.invalidation : ''}
${bd}

Please:
1. Confirm or challenge the setup thesis — is the logic sound?
2. What key risks or market factors are NOT captured in this data?
3. What is the optimal entry approach (limit at zone midpoint, wait for retest, etc.)?
4. Should I take T1 profit or hold for T2/T3 runners, and why?`;

  navigator.clipboard.writeText(prompt)
    .then(() => {
      toast('Prompt copied — paste it in Claude!');
      setTimeout(() => window.open('https://claude.ai/new', '_blank'), 400);
    })
    .catch(() => {
      window.open('https://claude.ai/new', '_blank');
      toast('Opened Claude — prompt copy failed (try HTTPS)', 'info');
    });
}

// ── Actions ────────────────────────────────────────────────────────────────
function dismiss(idx) {
  fetch('/dismiss/' + idx, { method: 'POST' });
  toast('Setup dismissed');
}
function rescan() {
  fetch('/rescan', { method: 'POST' });
  toast('Rescan triggered...', 'info');
}

// ── Countdown timer ────────────────────────────────────────────────────────
setInterval(() => {
  if (!G.next_scan_time || G.is_scanning) return;
  const secs = Math.max(0, Math.round(G.next_scan_time - Date.now() / 1000));
  const m = Math.floor(secs / 60), ss = secs % 60;
  const el = document.getElementById('next-scan');
  if (el) el.textContent = `Next scan in ${m}:${String(ss).padStart(2, '0')}`;
}, 1000);

// ── Helpers ────────────────────────────────────────────────────────────────
function fmtP(n) {
  if (!n || n <= 0) return '—';
  if (n >= 1000) return '$' + Math.round(n).toLocaleString();
  if (n >= 1)    return '$' + n.toFixed(2);
  if (n >= 0.01) return '$' + n.toFixed(4);
  return '$' + n.toFixed(6);
}
function escHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}
</script>
</body>
</html>"""
