"""
Rich terminal dashboard for Vault Radar v3.

ADHD-friendly layout: clear hierarchy, max 5 setups, silence = valid.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Callable

from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich import box
from rich.align import Align
from rich.columns import Columns

logger = logging.getLogger(__name__)


@dataclass
class DashboardState:
    """Everything the dashboard needs to render."""
    regime_label: str = "UNKNOWN"
    regime_confidence: int = 0
    btc_price: float = 0.0
    btc_change_pct: float = 0.0
    setups: list = field(default_factory=list)
    watches: list = field(default_factory=list)
    watchlist_data: list[dict] = field(default_factory=list)
    recent_alerts: list[dict] = field(default_factory=list)
    scan_stats: dict = field(default_factory=dict)
    last_scan_time: Optional[float] = None
    next_scan_time: Optional[float] = None
    is_scanning: bool = False
    api_weight_used: int = 0


def _regime_color(label: str) -> str:
    colors = {
        "RISK_ON": "green",
        "TRANSITIONAL": "yellow",
        "RISK_OFF": "red",
        "UNKNOWN": "dim",
    }
    return colors.get(label, "white")


def _regime_icon(label: str) -> str:
    icons = {"RISK_ON": "🟢", "TRANSITIONAL": "🟡", "RISK_OFF": "🔴", "UNKNOWN": "⚪"}
    return icons.get(label, "⚪")


def _tier_style(tier: str) -> str:
    return "bold green" if tier == "SETUP" else "yellow"


def _trend_arrow(trend: str) -> str:
    if "Bull" in trend:
        return "▲ [green]Bull[/green]"
    if "Bear" in trend:
        return "▼ [red]Bear[/red]"
    return "→ [dim]Range[/dim]"


def _time_ago(ts: float) -> str:
    diff = time.time() - ts
    if diff < 60:
        return f"{int(diff)}s ago"
    if diff < 3600:
        return f"{int(diff/60)}m ago"
    return f"{int(diff/3600)}h ago"


def _format_price(price: float) -> str:
    if price >= 1000:
        return f"${price:,.2f}"
    if price >= 1:
        return f"${price:.3f}"
    if price >= 0.01:
        return f"${price:.4f}"
    return f"${price:.6f}"


def _format_entry_zone(entry_zone: list) -> str:
    if len(entry_zone) == 2:
        return f"{_format_price(entry_zone[0])}-{_format_price(entry_zone[1])}"
    if entry_zone:
        return _format_price(entry_zone[0])
    return "N/A"


class VaultRadarDashboard:
    """
    Rich-based terminal UI for Vault Radar.
    Renders live updates and handles keyboard shortcuts.
    """

    def __init__(
        self,
        on_rescan: Optional[Callable] = None,
        on_dismiss: Optional[Callable] = None,
        on_notion: Optional[Callable] = None,
        on_expand: Optional[Callable] = None,
        on_quit: Optional[Callable] = None,
    ):
        self.console = Console()
        self.state = DashboardState()
        self._live: Optional[Live] = None
        self._selected_idx = 0

        # Callbacks
        self.on_rescan = on_rescan
        self.on_dismiss = on_dismiss
        self.on_notion = on_notion
        self.on_expand = on_expand
        self.on_quit = on_quit

    def update_state(self, **kwargs):
        """Update dashboard state and trigger re-render."""
        for k, v in kwargs.items():
            if hasattr(self.state, k):
                setattr(self.state, k, v)
        if self._live:
            self._live.update(self._render())

    def _render_header(self) -> Panel:
        """Top bar: BTC price, regime, scan status."""
        s = self.state

        btc_chg = s.btc_change_pct
        btc_color = "green" if btc_chg >= 0 else "red"
        btc_arrow = "▲" if btc_chg >= 0 else "▼"
        btc_str = f"BTC: {_format_price(s.btc_price)} [{btc_color}]{btc_arrow}{abs(btc_chg):.2f}%[/{btc_color}]"

        regime_color = _regime_color(s.regime_label)
        regime_icon = _regime_icon(s.regime_label)
        regime_str = (
            f"  {regime_icon} [{regime_color}]{s.regime_label}[/{regime_color}] "
            f"[dim]({s.regime_confidence}%)[/dim]"
        )

        if s.is_scanning:
            status_str = "  [yellow blink]● SCANNING...[/yellow blink]"
        elif s.next_scan_time:
            secs = max(0, int(s.next_scan_time - time.time()))
            status_str = f"  [dim]Next scan: {secs}s[/dim]"
        else:
            status_str = "  [dim]Idle[/dim]"

        weight_str = f"  [dim]API: {s.api_weight_used}/800[/dim]"

        title = Text("VAULT RADAR v3", style="bold white")
        content = Text.assemble(
            Text.from_markup(btc_str),
            Text.from_markup(regime_str),
            Text.from_markup(status_str),
            Text.from_markup(weight_str),
        )

        return Panel(
            Align.center(content),
            title=title,
            border_style="bright_blue",
            padding=(0, 1),
        )

    def _render_setups(self) -> Panel:
        """Main setups panel."""
        s = self.state
        all_signals = list(s.setups) + [w for w in s.watches]

        if not all_signals:
            empty = Text("No setups. Market is quiet. ☕", style="dim italic", justify="center")
            return Panel(
                Align.center(empty, vertical="middle"),
                title="[bold]SETUPS[/bold]",
                border_style="dim",
                height=12,
            )

        lines = []
        for idx, item in enumerate(all_signals[:7]):  # max 7 in view
            is_selected = idx == self._selected_idx

            # Determine if it's a TradeSetup or AnalysisResult (watch)
            is_setup = hasattr(item, "strategy_tag")

            if is_setup:
                tier = item.tier
                icon = "🟢" if tier == "SETUP" else "🟡"
                dir_str = f"[bold]{'LONG' if item.direction == 'LONG' else 'SHORT'}[/bold]"
                line1 = Text.from_markup(
                    f"{'▶ ' if is_selected else '  '}{icon} "
                    f"[bold]{item.symbol}[/bold] — {item.strategy_tag}  "
                    f"[dim]conf:{item.confidence}/100[/dim]"
                )
                line2 = Text.from_markup(
                    f"     Entry: {_format_entry_zone(item.entry_zone)} | "
                    f"Stop: {_format_price(item.stop_loss)} | "
                    f"T1: {_format_price(item.targets[0]) if item.targets else 'N/A'} | "
                    f"R:R: {item.risk_reward}:1"
                )
                if item.why_now:
                    line3 = Text.from_markup(f"     [dim]Why: {item.why_now[:80]}[/dim]")
                else:
                    line3 = None
            else:
                # Watch item (AnalysisResult)
                icon = "🟡"
                sym = item.symbol
                reason = item.watch_reason[:80] if item.watch_reason else "Approaching key level"
                line1 = Text.from_markup(
                    f"{'▶ ' if is_selected else '  '}{icon} [bold]{sym}[/bold] — Watch"
                )
                line2 = Text.from_markup(f"     [dim]{reason}[/dim]")
                line3 = None

            lines.append(line1)
            lines.append(line2)
            if line3:
                lines.append(line3)
            lines.append(Text("─" * 60, style="dim"))

        # Combine
        from rich.console import Group
        content = Group(*lines)

        return Panel(
            content,
            title=f"[bold]SETUPS[/bold] [dim]({len(s.setups)} active, {len(s.watches)} watching)[/dim]",
            border_style="green" if s.setups else "dim",
            padding=(0, 1),
        )

    def _render_watchlist(self) -> Panel:
        """Watchlist table with price, trend, RSI, RVOL."""
        s = self.state

        tbl = Table(
            box=box.SIMPLE,
            show_header=True,
            header_style="bold dim",
            padding=(0, 1),
        )
        tbl.add_column("Pair", min_width=14)
        tbl.add_column("Price", min_width=10, justify="right")
        tbl.add_column("4H Trend", min_width=12)
        tbl.add_column("RSI", min_width=5, justify="right")
        tbl.add_column("RVOL", min_width=7, justify="right")
        tbl.add_column("Setup", min_width=8)

        for item in s.watchlist_data[:10]:
            symbol = item.get("symbol", "")
            price = item.get("price", 0)
            trend = item.get("trend", "—")
            rsi = item.get("rsi", 0)
            rvol = item.get("rvol_pct", 100)
            setup_tag = item.get("setup_tag", "—")

            # Color RSI
            rsi_str = f"{rsi:.0f}"
            if rsi > 70:
                rsi_str = f"[red]{rsi_str}[/red]"
            elif rsi < 30:
                rsi_str = f"[green]{rsi_str}[/green]"
            else:
                rsi_str = f"[dim]{rsi_str}[/dim]"

            # Color RVOL
            rvol_str = f"{rvol:.0f}%"
            if rvol >= 300:
                rvol_str = f"[bold green]{rvol_str}[/bold green]"
            elif rvol >= 200:
                rvol_str = f"[green]{rvol_str}[/green]"
            elif rvol >= 150:
                rvol_str = f"[yellow]{rvol_str}[/yellow]"
            else:
                rvol_str = f"[dim]{rvol_str}[/dim]"

            setup_str = "🟢" if "SETUP" in setup_tag else ("🟡" if setup_tag != "—" else "—")

            tbl.add_row(
                symbol.replace("USDT", "/USDT"),
                _format_price(price),
                _trend_arrow(trend),
                Text.from_markup(rsi_str),
                Text.from_markup(rvol_str),
                setup_str,
            )

        return Panel(
            tbl,
            title="[bold]WATCHLIST[/bold]",
            border_style="blue",
            padding=(0, 0),
        )

    def _render_recent_alerts(self) -> Panel:
        """Last 5 alerts with status."""
        s = self.state

        tbl = Table(box=box.SIMPLE, show_header=True, header_style="dim", padding=(0, 1))
        tbl.add_column("Time", min_width=8)
        tbl.add_column("Symbol", min_width=12)
        tbl.add_column("Setup", min_width=20)
        tbl.add_column("Conf", min_width=5, justify="right")
        tbl.add_column("Status", min_width=10)

        for alert in s.recent_alerts[:5]:
            ts = alert.get("created_at", 0)
            time_str = datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "—"
            sym = alert.get("symbol", "")
            tag = alert.get("strategy_tag", "")[:20]
            conf = alert.get("confidence", 0)
            status = alert.get("status", "ACTIVE")

            status_styles = {
                "ACTIVE": "bold green",
                "TRIGGERED": "bold cyan",
                "EXPIRED": "dim",
                "DISMISSED": "dim red",
            }
            status_str = f"[{status_styles.get(status, 'white')}]{status}[/{status_styles.get(status, 'white')}]"

            tbl.add_row(
                time_str,
                sym.replace("USDT", ""),
                tag,
                str(conf),
                Text.from_markup(status_str),
            )

        if not s.recent_alerts:
            tbl.add_row("[dim]—[/dim]", "[dim]—[/dim]", "[dim]No alerts yet[/dim]", "—", "—")

        return Panel(
            tbl,
            title="[bold]RECENT ALERTS[/bold]",
            border_style="dim",
            padding=(0, 0),
        )

    def _render_scan_stats(self) -> Text:
        """One-line scan stats footer."""
        s = self.state
        stats = s.scan_stats

        parts = []
        if stats.get("pairs_scanned"):
            parts.append(f"{stats['pairs_scanned']} pairs scanned")
        if stats.get("pairs_screened"):
            parts.append(f"{stats['pairs_screened']} screened")
        if stats.get("setups_found") is not None:
            parts.append(f"{stats['setups_found']} setups")
        if s.last_scan_time:
            dur = stats.get("duration", 0)
            parts.append(f"scan took {dur:.1f}s")
        if stats.get("alerts_today") is not None:
            parts.append(f"alerts today: {stats['alerts_today']}")

        return Text(" | ".join(parts) if parts else "Waiting for first scan...", style="dim")

    def _render_help(self) -> Text:
        """Keyboard shortcut help line."""
        return Text(
            "  [r] rescan  [d] dismiss  [e] expand  [n] → Notion  [1-5] select  [q] quit",
            style="dim",
        )

    def _render(self):
        """Full dashboard render."""
        layout = Layout()
        layout.split_column(
            Layout(name="header", size=3),
            Layout(name="main"),
            Layout(name="footer", size=3),
        )
        layout["main"].split_row(
            Layout(name="left", ratio=2),
            Layout(name="right", ratio=1),
        )
        layout["left"].split_column(
            Layout(name="setups", ratio=3),
            Layout(name="alerts", ratio=2),
        )
        layout["right"].split_column(
            Layout(name="watchlist"),
        )

        layout["header"].update(self._render_header())
        layout["setups"].update(self._render_setups())
        layout["alerts"].update(self._render_recent_alerts())
        layout["watchlist"].update(self._render_watchlist())
        layout["footer"].update(
            Panel(
                Columns([self._render_scan_stats(), self._render_help()]),
                border_style="dim",
                padding=(0, 1),
            )
        )
        return layout

    def print_setup_detail(self, setup):
        """Full setup detail — shown on 'e' keypress."""
        self.console.print()
        self.console.rule(f"[bold]{setup.symbol} — {setup.strategy_tag}[/bold]")

        icon = "🟢" if setup.direction == "LONG" else "🔴"
        self.console.print(f"\n{icon} [bold]{setup.direction}[/bold] | Confidence: [bold]{setup.confidence}/100[/bold]")

        if setup.breakdown:
            self.console.print(
                f"  [dim]Breakdown: {setup.breakdown.summary()}[/dim]"
            )

        self.console.print(f"\n  Structure:  {setup.structure}")
        self.console.print(f"  Entry:      {_format_entry_zone(setup.entry_zone)}")
        self.console.print(f"  Stop:       {_format_price(setup.stop_loss)}")
        if setup.targets:
            self.console.print(
                f"  Targets:    T1:{_format_price(setup.targets[0])}  "
                f"T2:{_format_price(setup.targets[1]) if len(setup.targets)>1 else '—'}  "
                f"T3:{_format_price(setup.targets[2]) if len(setup.targets)>2 else '—'}"
            )
        self.console.print(f"  R:R:        {setup.risk_reward}:1")
        self.console.print()
        self.console.print("[bold]Evidence:[/bold]")
        for ev in setup.evidence:
            self.console.print(f"  • {ev}")

        self.console.print(f"\n[bold]Why now:[/bold] {setup.why_now}")
        self.console.print(f"[bold]Invalidation:[/bold] {setup.invalidation}")
        self.console.rule()

    async def run(self):
        """
        Start the live dashboard. Runs until 'q' is pressed.
        Keyboard input is handled via stdin in a separate task.
        """
        with Live(
            self._render(),
            console=self.console,
            refresh_per_second=1,
            screen=True,
        ) as live:
            self._live = live
            logger.info("Dashboard started")
            try:
                await self._keyboard_loop()
            finally:
                self._live = None

    async def _keyboard_loop(self):
        """Listen for keyboard input (non-blocking via asyncio)."""
        import sys
        import tty
        import termios

        fd = sys.stdin.fileno()
        try:
            old_settings = termios.tcgetattr(fd)
        except termios.error:
            # Not a real TTY (piped/non-interactive) — run without keyboard input
            logger.debug("stdin is not a TTY — keyboard shortcuts disabled")
            try:
                while True:
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                pass
            return

        try:
            tty.setraw(fd)
            while True:
                await asyncio.sleep(0.1)
                char = await asyncio.get_event_loop().run_in_executor(
                    None, self._read_char
                )
                if char:
                    await self._handle_key(char)
        except asyncio.CancelledError:
            pass
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    def _read_char(self) -> Optional[str]:
        """Read one char without blocking (returns None if no input)."""
        import sys
        import select
        if select.select([sys.stdin], [], [], 0)[0]:
            return sys.stdin.read(1)
        return None

    async def _handle_key(self, char: str):
        """Handle keyboard input."""
        char = char.lower()
        if char == "q":
            if self.on_quit:
                await self.on_quit()
        elif char == "r":
            if self.on_rescan:
                asyncio.create_task(self.on_rescan())
        elif char == "d":
            if self.on_dismiss:
                await self.on_dismiss(self._selected_idx)
        elif char == "e":
            all_setups = self.state.setups
            if all_setups and self._selected_idx < len(all_setups):
                self.print_setup_detail(all_setups[self._selected_idx])
        elif char == "n":
            if self.on_notion:
                all_setups = self.state.setups
                if all_setups and self._selected_idx < len(all_setups):
                    await self.on_notion(all_setups[self._selected_idx])
        elif char.isdigit() and 1 <= int(char) <= 9:
            self._selected_idx = int(char) - 1
            if self._live:
                self._live.update(self._render())
        elif char in ("\x1b[A", "\x1b[D"):  # up/left arrow
            self._selected_idx = max(0, self._selected_idx - 1)
            if self._live:
                self._live.update(self._render())
        elif char in ("\x1b[B", "\x1b[C"):  # down/right arrow
            self._selected_idx = min(len(self.state.setups) - 1, self._selected_idx + 1)
            if self._live:
                self._live.update(self._render())
