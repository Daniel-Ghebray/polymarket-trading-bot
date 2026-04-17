"""Comprehensive paper trading analysis from trade_logs.

Connects to Supabase via DATABASE_URL, runs all analysis queries,
writes docs/PAPER_TRADING_ANALYSIS.md, and prints key findings.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import asyncpg

# Ensure UTF-8 output on Windows (avoids cp1252 encode errors for —, ∞, ✅, etc.)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# Load .env early so DATABASE_URL is available at module level
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# Only include data from clean sessions (after duplicate-prevention fix)
CLEAN_FROM = datetime(2026, 4, 3, 7, 15, 0, tzinfo=UTC)

DATABASE_URL = os.environ.get("DATABASE_URL", "").lstrip("#").strip()
REPORT_PATH = Path(__file__).parent.parent / "docs" / "PAPER_TRADING_ANALYSIS.md"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wr(wins: int, total: int) -> str:
    return f"{wins / total * 100:.0f}%" if total else "—"


def _fmt_pnl(v: float | None) -> str:
    if v is None:
        return "—"
    return f"${v:+.2f}"


async def run() -> None:  # noqa: PLR0912, PLR0915
    url = DATABASE_URL
    if not url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        sys.exit(1)
    url = url.replace("postgres://", "postgresql://")
    conn = await asyncpg.connect(url, statement_cache_size=0)

    # ------------------------------------------------------------------
    # 0. High-level counts
    # ------------------------------------------------------------------
    total_rows = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs WHERE timestamp >= $1", CLEAN_FROM
    )
    outcomes = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs WHERE timestamp >= $1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    wins = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs"
        " WHERE timestamp >= $1 AND event_type='outcome'"
        " AND signal_was_correct=true",
        CLEAN_FROM,
    )
    losses = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs"
        " WHERE timestamp >= $1 AND event_type='outcome'"
        " AND signal_was_correct=false",
        CLEAN_FROM,
    )
    open_trades = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs"
        " WHERE timestamp >= $1 AND event_type='outcome'"
        " AND signal_was_correct IS NULL",
        CLEAN_FROM,
    )
    skips = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs WHERE timestamp >= $1 AND event_type='skip'",
        CLEAN_FROM,
    )
    total_pnl = await conn.fetchval(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    gross_profit = await conn.fetchval(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome' AND pnl_usd>0",
        CLEAN_FROM,
    )
    gross_loss = await conn.fetchval(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome' AND pnl_usd<0",
        CLEAN_FROM,
    )
    avg_win = await conn.fetchval(
        "SELECT COALESCE(AVG(pnl_usd),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome' AND pnl_usd>0",
        CLEAN_FROM,
    )
    avg_loss_val = await conn.fetchval(
        "SELECT COALESCE(AVG(pnl_usd),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome' AND pnl_usd<0",
        CLEAN_FROM,
    )
    best_trade = await conn.fetchval(
        "SELECT MAX(pnl_usd) FROM trade_logs WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    worst_trade = await conn.fetchval(
        "SELECT MIN(pnl_usd) FROM trade_logs WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    avg_edge = await conn.fetchval(
        "SELECT COALESCE(AVG(edge_at_detection),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    avg_hold = await conn.fetchval(
        "SELECT COALESCE(AVG(hold_time_minutes),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    avg_latency = await conn.fetchval(
        "SELECT COALESCE(AVG(execution_latency_ms),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    max_latency = await conn.fetchval(
        "SELECT COALESCE(MAX(execution_latency_ms),0) FROM trade_logs"
        " WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )

    win_rate = wins / outcomes * 100 if outcomes else 0.0
    profit_factor = (
        abs(gross_profit / gross_loss) if gross_loss and gross_loss != 0 else float("inf")
    )

    # ------------------------------------------------------------------
    # 1. Hourly breakdown (UTC hour-of-day aggregated across all days)
    # ------------------------------------------------------------------
    hourly_hod = await conn.fetch(
        """SELECT
               EXTRACT(HOUR FROM timestamp)::int AS hour_of_day,
               COUNT(*) FILTER (WHERE event_type='outcome') AS trades,
               COUNT(*) FILTER (WHERE event_type='outcome' AND signal_was_correct=true) AS wins,
               COALESCE(SUM(pnl_usd) FILTER (WHERE event_type='outcome'), 0) AS pnl
           FROM trade_logs
           WHERE timestamp >= $1
           GROUP BY 1
           ORDER BY 1""",
        CLEAN_FROM,
    )
    active_hours = {r["hour_of_day"] for r in hourly_hod if (r["trades"] or 0) > 0}
    zero_trade_hours = [h for h in range(24) if h not in active_hours]

    # Calendar-day hourly breakdown (newest 7 days)
    hourly_cal = await conn.fetch(
        """SELECT
               DATE_TRUNC('hour', timestamp) AS hour,
               COUNT(*) FILTER (WHERE event_type='outcome') AS trades,
               COUNT(*) FILTER (WHERE event_type='outcome' AND signal_was_correct=true) AS wins,
               COALESCE(SUM(pnl_usd) FILTER (WHERE event_type='outcome'), 0) AS pnl
           FROM trade_logs
           WHERE timestamp >= $1
           GROUP BY 1
           ORDER BY 1""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------
    # 2. Best and worst trading days
    # ------------------------------------------------------------------
    daily = await conn.fetch(
        """SELECT
               DATE_TRUNC('day', timestamp)::date AS day,
               COUNT(*) FILTER (WHERE event_type='outcome') AS trades,
               COUNT(*) FILTER (WHERE event_type='outcome' AND signal_was_correct=true) AS wins,
               COALESCE(SUM(pnl_usd) FILTER (WHERE event_type='outcome'), 0) AS pnl
           FROM trade_logs
           WHERE timestamp >= $1
           GROUP BY 1
           ORDER BY 1""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------
    # 3. Edge tier breakdown
    # ------------------------------------------------------------------
    edge_tiers = await conn.fetch(
        """SELECT
               CASE
                   WHEN edge_at_detection >= 0.15 THEN '15%+'
                   WHEN edge_at_detection >= 0.10 THEN '10–15%'
                   WHEN edge_at_detection >= 0.05 THEN '5–10%'
                   ELSE '<5%'
               END AS tier,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct=true) AS wins,
               COALESCE(AVG(pnl_usd), 0) AS avg_pnl,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type='outcome'
           GROUP BY 1
           ORDER BY MIN(edge_at_detection) DESC NULLS LAST""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------
    # 4. Side breakdown
    # ------------------------------------------------------------------
    side_rows = await conn.fetch(
        """SELECT
               side,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct=true) AS wins,
               COALESCE(AVG(pnl_usd), 0) AS avg_pnl,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type='outcome'
           GROUP BY 1
           ORDER BY 1""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------
    # 5. Position size buckets
    # ------------------------------------------------------------------
    size_rows = await conn.fetch(
        """SELECT
               CASE
                   WHEN position_size_usd >= 75  THEN '$75+'
                   WHEN position_size_usd >= 50  THEN '$50–75'
                   WHEN position_size_usd >= 25  THEN '$25–50'
                   WHEN position_size_usd >= 10  THEN '$10–25'
                   ELSE '<$10'
               END AS bucket,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct=true) AS wins,
               COALESCE(AVG(pnl_usd), 0) AS avg_pnl,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type='outcome'
           GROUP BY 1
           ORDER BY MIN(position_size_usd) DESC NULLS LAST""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------
    # 6. Signal quality
    # ------------------------------------------------------------------
    sig_quality = await conn.fetchrow(
        """SELECT
               COALESCE(AVG(edge_at_detection), 0)  AS avg_edge_detect,
               COALESCE(AVG(edge_at_submission), 0) AS avg_edge_submit,
               COALESCE(AVG(edge_decay), 0)         AS avg_decay,
               COALESCE(AVG(signal_age_ms), 0)      AS avg_age_ms,
               COALESCE(MAX(signal_age_ms), 0)      AS max_age_ms,
               COUNT(*) FILTER (WHERE edge_decay IS NOT NULL) AS decay_tracked,
               COUNT(*) FILTER (WHERE signal_age_ms > 200)    AS stale_signals
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type='outcome'""",
        CLEAN_FROM,
    )
    sig_skipped = await conn.fetchrow(
        """SELECT
               COALESCE(AVG(edge_at_detection), 0)  AS avg_edge_detect,
               COALESCE(AVG(signal_age_ms), 0)      AS avg_age_ms
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type='skip'""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------
    # 7. Skip reasons
    # ------------------------------------------------------------------
    skip_reasons = await conn.fetch(
        """SELECT skip_reason AS reason, COUNT(*) AS cnt
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type='skip'
           GROUP BY 1
           ORDER BY 2 DESC
           LIMIT 20""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------
    # 8. Win/loss streaks (Python, ordered by timestamp)
    # ------------------------------------------------------------------
    ordered = await conn.fetch(
        """SELECT signal_was_correct AS correct, timestamp
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type='outcome'
           ORDER BY timestamp""",
        CLEAN_FROM,
    )
    max_win_streak = cur_win = 0
    max_loss_streak = cur_loss = 0
    for r in ordered:
        if r["correct"] is True:
            cur_win += 1
            cur_loss = 0
            max_win_streak = max(max_win_streak, cur_win)
        elif r["correct"] is False:
            cur_loss += 1
            cur_win = 0
            max_loss_streak = max(max_loss_streak, cur_loss)
        else:
            cur_win = cur_loss = 0  # open trade resets streak

    # ------------------------------------------------------------------
    # 9. Running drawdown
    # ------------------------------------------------------------------
    pnl_series = await conn.fetch(
        """SELECT pnl_usd AS pnl FROM trade_logs
           WHERE timestamp >= $1 AND event_type='outcome'
           ORDER BY timestamp""",
        CLEAN_FROM,
    )
    peak = cumulative = max_drawdown = 0.0
    for r in pnl_series:
        p = float(r["pnl"] or 0.0)
        cumulative += p
        if cumulative > peak:
            peak = cumulative
        dd = peak - cumulative
        if dd > max_drawdown:
            max_drawdown = dd

    # ------------------------------------------------------------------
    # 10. Latency percentiles
    # ------------------------------------------------------------------
    lat_p50 = await conn.fetchval(
        "SELECT PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY execution_latency_ms)"
        " FROM trade_logs WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    lat_p95 = await conn.fetchval(
        "SELECT PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY execution_latency_ms)"
        " FROM trade_logs WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )
    lat_p99 = await conn.fetchval(
        "SELECT PERCENTILE_CONT(0.99) WITHIN GROUP (ORDER BY execution_latency_ms)"
        " FROM trade_logs WHERE timestamp>=$1 AND event_type='outcome'",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------
    # 11. Market type
    # ------------------------------------------------------------------
    market_types = await conn.fetch(
        """SELECT market_type,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct=true) AS wins,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type='outcome'
           GROUP BY 1 ORDER BY 2 DESC""",
        CLEAN_FROM,
    )

    await conn.close()

    # ==================================================================
    # Build markdown report
    # ==================================================================
    generated_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = []

    def h1(t: str) -> None:
        lines.append(f"# {t}\n")

    def h2(t: str) -> None:
        lines.append(f"\n## {t}\n")

    def h3(t: str) -> None:
        lines.append(f"\n### {t}\n")

    def row(*cells: str) -> None:
        lines.append("| " + " | ".join(cells) + " |")

    def sep(*ws: int) -> None:
        lines.append("| " + " | ".join("-" * w for w in ws) + " |")

    h1("Paper Trading Analysis Report")
    lines.append(f"_Generated: {generated_at}_  ")
    lines.append(f"_Clean-session data from: `{CLEAN_FROM.strftime('%Y-%m-%d %H:%M UTC')}`_\n")

    # ── Overall summary ──────────────────────────────────────────────────
    h2("Overall Summary")
    row("Metric", "Value")
    sep(32, 20)
    row("Total log rows", f"{total_rows:,}")
    row("Completed trades", f"{outcomes:,}")
    row("Open (unresolved)", f"{open_trades:,}")
    row("Wins", f"{wins:,}")
    row("Losses", f"{losses:,}")
    row("Win rate", f"**{win_rate:.1f}%**")
    row("Skipped signals", f"{skips:,}")
    row("Total P&L", f"**{_fmt_pnl(total_pnl)}**")
    row("Gross profit", f"${gross_profit:.2f}")
    row("Gross loss", f"${abs(gross_loss):.2f}")
    row("Profit factor", f"{profit_factor:.2f}x" if profit_factor != float("inf") else "∞")
    row("Avg win", f"${avg_win:.2f}")
    row("Avg loss", f"${abs(avg_loss_val):.2f}")
    row("Best trade", f"${best_trade:+.2f}" if best_trade is not None else "—")
    row("Worst trade", f"${worst_trade:+.2f}" if worst_trade is not None else "—")
    row("Avg edge at detection", f"{avg_edge * 100:.1f}%")
    row("Avg hold time", f"{avg_hold:.1f} min")
    row("Max win streak", str(max_win_streak))
    row("Max loss streak", str(max_loss_streak))
    row("Max drawdown", f"${max_drawdown:.2f}")

    # ── Best and worst days ───────────────────────────────────────────────
    h2("Daily Performance")
    row("Date (UTC)", "Trades", "Wins", "Win %", "P&L")
    sep(12, 8, 6, 8, 12)
    for r in daily:
        t = r["trades"] or 0
        w = r["wins"] or 0
        row(str(r["day"]), str(t), str(w), _wr(w, t), _fmt_pnl(float(r["pnl"])))

    if daily:
        sorted_days = sorted(daily, key=lambda r: float(r["pnl"] or 0))
        worst_day = sorted_days[0]
        best_day = sorted_days[-1]
        lines.append(
            f"\n**Best day:** {best_day['day']}  —  "
            f"{_fmt_pnl(float(best_day['pnl']))}  "
            f"({best_day['wins'] or 0}/{best_day['trades'] or 0} win rate)"
        )
        lines.append(
            f"\n**Worst day:** {worst_day['day']}  —  "
            f"{_fmt_pnl(float(worst_day['pnl']))}  "
            f"({worst_day['wins'] or 0}/{worst_day['trades'] or 0} win rate)"
        )

    # ── Hourly breakdown (hour-of-day across all days) ────────────────────
    h2("Hourly Pattern (UTC hour-of-day, aggregated)")
    row("Hour (UTC)", "Trades", "Wins", "Win %", "P&L", "Active?")
    sep(12, 8, 6, 8, 12, 8)
    hod_map = {r["hour_of_day"]: r for r in hourly_hod}
    for h in range(24):
        r = hod_map.get(h)
        if r:
            t = r["trades"] or 0
            w = r["wins"] or 0
            row(f"{h:02d}:00", str(t), str(w), _wr(w, t), _fmt_pnl(float(r["pnl"])), "✅")
        else:
            row(f"{h:02d}:00", "0", "—", "—", "—", "⬜ gap")

    lines.append(f"\n**Zero-trade UTC hours:** {len(zero_trade_hours)}/24")
    if zero_trade_hours:
        gap_str = ", ".join(f"{h:02d}:00" for h in zero_trade_hours)
        lines.append(f"  - Hours: `{gap_str}`")

    # ── Calendar-hour breakdown ───────────────────────────────────────────
    h2("Hourly Breakdown (calendar — all hours)")
    row("Hour (UTC)", "Trades", "Wins", "Win %", "P&L")
    sep(20, 8, 6, 8, 12)
    for r in hourly_cal:
        t = r["trades"] or 0
        w = r["wins"] or 0
        hr_str = r["hour"].strftime("%Y-%m-%d %H:00") if r["hour"] else "?"
        row(hr_str, str(t), str(w), _wr(w, t), _fmt_pnl(float(r["pnl"])))

    # ── Edge tier ─────────────────────────────────────────────────────────
    h2("Win Rate by Edge Tier")
    row("Edge Tier", "Trades", "Wins", "Win %", "Avg P&L", "Total P&L")
    sep(10, 8, 6, 8, 10, 12)
    for r in edge_tiers:
        t = r["trades"] or 0
        w = r["wins"] or 0
        row(
            r["tier"] or "?",
            str(t),
            str(w),
            _wr(w, t),
            _fmt_pnl(float(r["avg_pnl"])),
            _fmt_pnl(float(r["total_pnl"])),
        )

    # ── Side breakdown ────────────────────────────────────────────────────
    h2("Win Rate by Side (YES vs NO)")
    row("Side", "Trades", "Wins", "Win %", "Avg P&L", "Total P&L")
    sep(6, 8, 6, 8, 10, 12)
    for r in side_rows:
        t = r["trades"] or 0
        w = r["wins"] or 0
        row(
            r["side"] or "?",
            str(t),
            str(w),
            _wr(w, t),
            _fmt_pnl(float(r["avg_pnl"])),
            _fmt_pnl(float(r["total_pnl"])),
        )

    # ── Position size ─────────────────────────────────────────────────────
    h2("Win Rate by Position Size")
    row("Size Bucket", "Trades", "Wins", "Win %", "Avg P&L", "Total P&L")
    sep(10, 8, 6, 8, 10, 12)
    for r in size_rows:
        t = r["trades"] or 0
        w = r["wins"] or 0
        row(
            r["bucket"] or "?",
            str(t),
            str(w),
            _wr(w, t),
            _fmt_pnl(float(r["avg_pnl"])),
            _fmt_pnl(float(r["total_pnl"])),
        )

    # ── Signal quality ────────────────────────────────────────────────────
    h2("Signal Quality")
    h3("Traded Signals")
    row("Metric", "Value")
    sep(35, 20)
    row("Avg edge at detection", f"{float(sig_quality['avg_edge_detect']) * 100:.1f}%")
    row("Avg edge at submission", f"{float(sig_quality['avg_edge_submit']) * 100:.1f}%")
    if sig_quality["decay_tracked"] > 0:
        row("Avg edge decay", f"{float(sig_quality['avg_decay']) * 100:.2f}%")
        row("Trades with decay tracked", str(sig_quality["decay_tracked"]))
    else:
        row("Avg edge decay", "N/A (not tracked)")
    row("Avg signal age", f"{float(sig_quality['avg_age_ms']):.0f} ms")
    row("Max signal age", f"{float(sig_quality['max_age_ms']):.0f} ms")
    row("Stale signals traded (>200ms)", str(sig_quality["stale_signals"]))

    h3("Skipped Signals")
    row("Metric", "Value")
    sep(35, 20)
    row("Avg edge at detection (skips)", f"{float(sig_skipped['avg_edge_detect']) * 100:.1f}%")
    row("Avg signal age (skips)", f"{float(sig_skipped['avg_age_ms']):.0f} ms")

    # ── Market type ───────────────────────────────────────────────────────
    h2("Trades by Market Type")
    row("Market Type", "Trades", "Wins", "Win %", "Total P&L")
    sep(20, 8, 6, 8, 12)
    for r in market_types:
        t = r["trades"] or 0
        w = r["wins"] or 0
        row(r["market_type"] or "?", str(t), str(w), _wr(w, t), _fmt_pnl(float(r["total_pnl"])))

    # ── Skip reasons ──────────────────────────────────────────────────────
    h2("Skip Reason Breakdown")
    row("Reason", "Count", "% of all skips")
    sep(35, 8, 16)
    for r in skip_reasons:
        pct = r["cnt"] / skips * 100 if skips else 0
        row(r["reason"] or "unknown", f"{r['cnt']:,}", f"{pct:.1f}%")

    # ── Execution latency ─────────────────────────────────────────────────
    h2("Execution Latency")
    row("Percentile", "Latency (ms)")
    sep(12, 14)
    row("p50", f"{lat_p50:.0f}" if lat_p50 else "—")
    row("p95", f"{lat_p95:.0f}" if lat_p95 else "—")
    row("p99", f"{lat_p99:.0f}" if lat_p99 else "—")
    row("Max", f"{max_latency:.0f}")
    row("Mean", f"{avg_latency:.0f}")

    # ── Key findings ──────────────────────────────────────────────────────
    h2("Key Findings")
    findings: list[str] = []

    if outcomes == 0:
        findings.append("No completed trades in the analysis window yet.")
    else:
        # Win rate
        if win_rate >= 60:
            findings.append(f"**Win rate {win_rate:.1f}%** — strong signal quality (target >55%).")
        elif win_rate >= 50:
            findings.append(
                f"Win rate {win_rate:.1f}% — above breakeven but marginal; monitor closely."
            )
        else:
            findings.append(f"⚠️ Win rate {win_rate:.1f}% — below 50%, strategy may lack real edge.")

        # P&L
        if total_pnl > 0:
            findings.append(f"Net profitable: **{_fmt_pnl(total_pnl)}** over {outcomes} trades.")
        else:
            findings.append(f"Net loss: **{_fmt_pnl(total_pnl)}** over {outcomes} trades.")

        # Profit factor
        if profit_factor == float("inf"):
            findings.append("Profit factor: ∞ (no losing trades recorded).")
        elif profit_factor >= 1.5:
            findings.append(f"Profit factor {profit_factor:.2f}x — strong risk/reward ratio.")
        elif profit_factor >= 1.0:
            findings.append(f"Profit factor {profit_factor:.2f}x — marginally positive.")
        else:
            findings.append(
                f"⚠️ Profit factor {profit_factor:.2f}x — gross losses exceed gross profits."
            )

        # Streaks
        if max_loss_streak >= 5:
            findings.append(
                f"⚠️ Max loss streak {max_loss_streak} — review circuit breaker accuracy threshold."
            )
        else:
            findings.append(f"Max loss streak: {max_loss_streak} — within acceptable range.")

        # Drawdown
        if max_drawdown > 0:
            remaining = 5000 - max_drawdown
            findings.append(
                f"Max drawdown: **${max_drawdown:.2f}**"
                f" (${remaining:.0f} remaining of $5,000 paper capital)."
            )

        # Liquidity gaps
        if len(zero_trade_hours) > 12:
            active_count = 24 - len(zero_trade_hours)
            findings.append(
                f"⚠️ Trading only active in {active_count}/24 UTC hours"
                " — check Polymarket market availability."
            )
        elif zero_trade_hours:
            gap_str = ", ".join(f"{h:02d}:00" for h in zero_trade_hours[:6])
            ellipsis = "…" if len(zero_trade_hours) > 6 else ""
            findings.append(
                f"Zero-trade UTC hours: {len(zero_trade_hours)}/24 — {gap_str}{ellipsis}."
            )

        # Signal quality
        decay = float(sig_quality["avg_decay"])
        age_ms = float(sig_quality["avg_age_ms"])
        if sig_quality["decay_tracked"] > 0 and decay > 0.005:
            detect_edge = float(sig_quality["avg_edge_detect"])
            loss_pct = decay / detect_edge * 100 if detect_edge else 0
            findings.append(
                f"Edge decay averaging {decay * 100:.2f}%"
                f" — signals are losing ~{loss_pct:.0f}%"
                " of detected edge by submission."
            )
        if age_ms > 150:
            findings.append(
                f"⚠️ Avg signal age {age_ms:.0f}ms approaching 200ms limit"
                " — optimize the signal-to-order path."
            )
        else:
            findings.append(f"Signal age healthy: {age_ms:.0f}ms avg (limit 200ms).")

        # Latency
        if avg_latency and avg_latency < 100:
            p95_str = f"{lat_p95:.0f}" if lat_p95 else "?"
            findings.append(
                f"Execution latency healthy: {avg_latency:.0f}ms mean, {p95_str}ms p95."
            )
        elif avg_latency:
            findings.append(
                f"⚠️ Execution latency elevated: {avg_latency:.0f}ms mean — investigate."
            )

        # Skip rate
        skip_pct = skips / (skips + outcomes) * 100 if (skips + outcomes) else 0
        findings.append(
            f"{skip_pct:.1f}% of signals were skipped ({skips:,} skips vs {outcomes:,} trades)."
        )

    for finding in findings:
        lines.append(f"- {finding}")

    lines.append("\n---\n")
    lines.append(f"_Report generated by `scripts/run_analysis.py` · {generated_at}_\n")

    report = "\n".join(lines)
    REPORT_PATH.write_text(report, encoding="utf-8")

    # ==================================================================
    # Terminal summary
    # ==================================================================
    print("\n" + "=" * 62)
    print("  PAPER TRADING ANALYSIS — KEY METRICS")
    print("=" * 62)
    print(f"  Trades:          {outcomes}  (W:{wins}  L:{losses}  Open:{open_trades})")
    print(f"  Win rate:        {win_rate:.1f}%")
    print(f"  Total P&L:       ${total_pnl:+.2f}")
    pf_str = f"{profit_factor:.2f}x" if profit_factor != float("inf") else "∞"
    avg_l = f"${abs(avg_loss_val):.2f}"
    print(f"  Profit factor:   {pf_str}  (avg win ${avg_win:.2f} / avg loss {avg_l})")
    print("  Best/worst day:  ", end="")
    if daily:
        bd = max(daily, key=lambda r: float(r["pnl"] or 0))
        wd = min(daily, key=lambda r: float(r["pnl"] or 0))
        bd_str = f"{bd['day']} ({_fmt_pnl(float(bd['pnl']))})"
        wd_str = f"{wd['day']} ({_fmt_pnl(float(wd['pnl']))})"
        print(f"{bd_str}  /  {wd_str}")
    else:
        print("—")
    edge_sub = float(sig_quality["avg_edge_submit"]) * 100
    print(f"  Avg edge:        {avg_edge * 100:.1f}%  (detect) -> {edge_sub:.1f}%  (submit)")
    age_avg = float(sig_quality["avg_age_ms"])
    age_max = float(sig_quality["max_age_ms"])
    print(f"  Signal age:      {age_avg:.0f}ms avg  (max {age_max:.0f}ms)")
    p50_str = f"{lat_p50:.0f}" if lat_p50 else "?"
    p95_str = f"{lat_p95:.0f}" if lat_p95 else "?"
    print(f"  Latency p50/p95: {p50_str}/{p95_str} ms")
    print(f"  Max drawdown:    ${max_drawdown:.2f}")
    print(f"  Streak (W/L):    {max_win_streak} / {max_loss_streak}")
    active_h = 24 - len(zero_trade_hours)
    gap_h = len(zero_trade_hours)
    print(f"  Active hours:    {active_h}/24 UTC  (gaps: {gap_h}h)")
    print(f"  Skips:           {skips:,}")
    print("=" * 62)
    print("\nKey findings:")
    for f in findings:
        clean = f.replace("**", "")
        print(f"  • {clean}")
    print(f"\nFull report: {REPORT_PATH}\n")


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    asyncio.run(run())
