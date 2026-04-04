"""Run Supabase analysis on trade_logs and generate PAPER_TRADING_ANALYSIS.md."""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import asyncpg

CLEAN_FROM = datetime(2026, 4, 3, 7, 15, 0, tzinfo=timezone.utc)

DATABASE_URL = os.environ.get("DATABASE_URL", "").lstrip("#").strip()

REPORT_PATH = Path(__file__).parent.parent / "docs" / "PAPER_TRADING_ANALYSIS.md"


async def run() -> None:  # noqa: PLR0912, PLR0915
    url = DATABASE_URL
    if not url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        sys.exit(1)
    url = url.replace("postgres://", "postgresql://")

    conn = await asyncpg.connect(url, statement_cache_size=0)

    # ------------------------------------------------------------------ #
    # 0. Overview counts
    # ------------------------------------------------------------------ #
    total = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs WHERE timestamp >= $1", CLEAN_FROM
    )
    outcomes = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs WHERE timestamp >= $1 AND event_type = 'outcome'",
        CLEAN_FROM,
    )
    skips = await conn.fetchval(
        "SELECT COUNT(*) FROM trade_logs WHERE timestamp >= $1 AND event_type = 'skip'",
        CLEAN_FROM,
    )
    wins = await conn.fetchval(
        """SELECT COUNT(*) FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
             AND signal_was_correct = true""",
        CLEAN_FROM,
    )
    losses = await conn.fetchval(
        """SELECT COUNT(*) FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
             AND signal_was_correct = false""",
        CLEAN_FROM,
    )
    total_pnl = await conn.fetchval(
        """SELECT COALESCE(SUM(pnl_usd), 0)
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'""",
        CLEAN_FROM,
    )
    gross_profit = await conn.fetchval(
        """SELECT COALESCE(SUM(pnl_usd), 0)
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome' AND pnl_usd > 0""",
        CLEAN_FROM,
    )
    gross_loss = await conn.fetchval(
        """SELECT COALESCE(SUM(pnl_usd), 0)
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome' AND pnl_usd < 0""",
        CLEAN_FROM,
    )
    avg_win = await conn.fetchval(
        """SELECT COALESCE(AVG(pnl_usd), 0)
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome' AND pnl_usd > 0""",
        CLEAN_FROM,
    )
    avg_loss = await conn.fetchval(
        """SELECT COALESCE(AVG(pnl_usd), 0)
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome' AND pnl_usd < 0""",
        CLEAN_FROM,
    )
    avg_edge = await conn.fetchval(
        """SELECT COALESCE(AVG(edge_at_detection), 0)
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'""",
        CLEAN_FROM,
    )
    avg_latency = await conn.fetchval(
        """SELECT COALESCE(AVG(execution_latency_ms), 0)
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'""",
        CLEAN_FROM,
    )
    max_latency = await conn.fetchval(
        """SELECT COALESCE(MAX(execution_latency_ms), 0)
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'""",
        CLEAN_FROM,
    )

    win_rate = (wins / outcomes * 100) if outcomes else 0.0
    profit_factor = (
        abs(gross_profit / gross_loss)
        if gross_loss and gross_loss != 0
        else float("inf")
    )

    # ------------------------------------------------------------------ #
    # 1. Hourly breakdown
    # ------------------------------------------------------------------ #
    hourly = await conn.fetch(
        """SELECT
               DATE_TRUNC('hour', timestamp) AS hour,
               COUNT(*) FILTER (WHERE event_type = 'outcome') AS trades,
               COUNT(*) FILTER (WHERE event_type = 'outcome' AND signal_was_correct = true) AS wins,
               COALESCE(SUM(pnl_usd) FILTER (WHERE event_type = 'outcome'), 0) AS pnl
           FROM trade_logs
           WHERE timestamp >= $1
           GROUP BY 1
           ORDER BY 1""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------ #
    # 2. Skip reason breakdown
    # ------------------------------------------------------------------ #
    skip_reasons = await conn.fetch(
        """SELECT
               skip_reason AS reason,
               COUNT(*) AS cnt
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'skip'
           GROUP BY 1
           ORDER BY 2 DESC
           LIMIT 20""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------ #
    # 3. Edge tier analysis
    # ------------------------------------------------------------------ #
    edge_tiers = await conn.fetch(
        """SELECT
               CASE
                   WHEN edge_at_detection >= 0.15 THEN '15%+'
                   WHEN edge_at_detection >= 0.10 THEN '10-15%'
                   WHEN edge_at_detection >= 0.05 THEN '5-10%'
                   ELSE '<5%'
               END AS tier,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct = true) AS wins,
               COALESCE(AVG(pnl_usd), 0) AS avg_pnl,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
           GROUP BY 1
           ORDER BY 1 DESC""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------ #
    # 4. Side breakdown (YES/NO)
    # ------------------------------------------------------------------ #
    side_rows = await conn.fetch(
        """SELECT
               side,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct = true) AS wins,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
           GROUP BY 1
           ORDER BY 1""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------ #
    # 5. Confidence multiplier breakdown
    # ------------------------------------------------------------------ #
    conf_rows = await conn.fetch(
        """SELECT
               confidence_multiplier AS mult,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct = true) AS wins,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
           GROUP BY 1
           ORDER BY 1 DESC""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------ #
    # 6. Position size buckets
    # ------------------------------------------------------------------ #
    size_rows = await conn.fetch(
        """SELECT
               CASE
                   WHEN position_size_usd >= 50 THEN '$50+'
                   WHEN position_size_usd >= 20 THEN '$20-50'
                   WHEN position_size_usd >= 10 THEN '$10-20'
                   ELSE '<$10'
               END AS bucket,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct = true) AS wins,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
           GROUP BY 1
           ORDER BY 1 DESC""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------ #
    # 7. Latency percentiles
    # ------------------------------------------------------------------ #
    latency_p50 = await conn.fetchval(
        """SELECT PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY execution_latency_ms)
           FROM trade_logs WHERE timestamp >= $1 AND event_type = 'outcome'""",
        CLEAN_FROM,
    )
    latency_p95 = await conn.fetchval(
        """SELECT PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY execution_latency_ms)
           FROM trade_logs WHERE timestamp >= $1 AND event_type = 'outcome'""",
        CLEAN_FROM,
    )
    latency_p99 = await conn.fetchval(
        """SELECT PERCENTILE_CONT(0.99) WITHIN GROUP (ORDER BY execution_latency_ms)
           FROM trade_logs WHERE timestamp >= $1 AND event_type = 'outcome'""",
        CLEAN_FROM,
    )

    # ------------------------------------------------------------------ #
    # 8. Win/loss streaks (Python)
    # ------------------------------------------------------------------ #
    ordered = await conn.fetch(
        """SELECT signal_was_correct AS correct
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
           ORDER BY timestamp""",
        CLEAN_FROM,
    )
    max_win_streak = cur_win = 0
    max_loss_streak = cur_loss = 0
    for r in ordered:
        if r["correct"]:
            cur_win += 1
            cur_loss = 0
            max_win_streak = max(max_win_streak, cur_win)
        else:
            cur_loss += 1
            cur_win = 0
            max_loss_streak = max(max_loss_streak, cur_loss)

    # ------------------------------------------------------------------ #
    # 9. Running drawdown
    # ------------------------------------------------------------------ #
    pnl_series = await conn.fetch(
        """SELECT pnl_usd AS pnl FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
           ORDER BY timestamp""",
        CLEAN_FROM,
    )
    peak = cumulative = max_drawdown = 0.0
    for r in pnl_series:
        p = r["pnl"] or 0.0
        cumulative += p
        if cumulative > peak:
            peak = cumulative
        dd = peak - cumulative
        if dd > max_drawdown:
            max_drawdown = dd

    # ------------------------------------------------------------------ #
    # 10. Market type breakdown
    # ------------------------------------------------------------------ #
    market_types = await conn.fetch(
        """SELECT
               market_type,
               COUNT(*) AS trades,
               COUNT(*) FILTER (WHERE signal_was_correct = true) AS wins,
               COALESCE(SUM(pnl_usd), 0) AS total_pnl
           FROM trade_logs
           WHERE timestamp >= $1 AND event_type = 'outcome'
           GROUP BY 1
           ORDER BY 2 DESC""",
        CLEAN_FROM,
    )

    await conn.close()

    # ------------------------------------------------------------------ #
    # Build report
    # ------------------------------------------------------------------ #
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = []

    def h1(text: str) -> None:
        lines.append(f"# {text}\n")

    def h2(text: str) -> None:
        lines.append(f"\n## {text}\n")

    def trow(*cells: str) -> None:
        lines.append("| " + " | ".join(cells) + " |")

    def sep(*widths: int) -> None:
        lines.append("| " + " | ".join("-" * w for w in widths) + " |")

    h1("Paper Trading Analysis Report")
    lines.append(f"_Generated: {generated_at}_  \n")
    lines.append(f"_Clean session data from: `{CLEAN_FROM.isoformat()}`_\n")

    # ----- Overall summary -----
    h2("Overall Summary")
    trow("Metric", "Value")
    sep(30, 20)
    trow("Total log rows", f"{total:,}")
    trow("Trades (outcomes)", f"{outcomes:,}")
    trow("Wins", f"{wins:,}")
    trow("Losses", f"{losses:,}")
    trow("Skipped signals", f"{skips:,}")
    trow("Win rate", f"{win_rate:.1f}%")
    trow("Total P&L", f"${total_pnl:+.2f}")
    trow("Gross profit", f"${gross_profit:.2f}")
    trow("Gross loss", f"${gross_loss:.2f}")
    trow(
        "Profit factor",
        f"{profit_factor:.2f}x" if profit_factor != float("inf") else "∞",
    )
    trow("Avg win", f"${avg_win:.2f}")
    trow("Avg loss", f"${avg_loss:.2f}")
    trow("Avg edge at detection", f"{avg_edge * 100:.1f}%")
    trow("Avg execution latency", f"{avg_latency:.0f} ms")
    trow("Max execution latency", f"{max_latency:.0f} ms")
    trow("Max win streak", str(max_win_streak))
    trow("Max loss streak", str(max_loss_streak))
    trow("Max drawdown", f"${max_drawdown:.2f}")

    # ----- Hourly breakdown -----
    h2("Hourly Breakdown (UTC)")
    trow("Hour (UTC)", "Trades", "Wins", "Win %", "P&L")
    sep(20, 8, 6, 8, 10)
    for r in hourly:
        t = r["trades"] or 0
        w = r["wins"] or 0
        wr = f"{w / t * 100:.0f}%" if t else "—"
        hr_str = r["hour"].strftime("%Y-%m-%d %H:00") if r["hour"] else "?"
        trow(hr_str, str(t), str(w), wr, f"${r['pnl']:+.2f}")

    # ----- Market type -----
    h2("Trades by Market Type")
    trow("Market Type", "Trades", "Wins", "Win %", "Total P&L")
    sep(20, 8, 6, 8, 12)
    for r in market_types:
        t = r["trades"] or 0
        w = r["wins"] or 0
        wr = f"{w / t * 100:.0f}%" if t else "—"
        trow(r["market_type"] or "?", str(t), str(w), wr, f"${r['total_pnl']:+.2f}")

    # ----- Edge tier -----
    h2("Edge Tier Analysis")
    trow("Edge Tier", "Trades", "Wins", "Win %", "Avg P&L", "Total P&L")
    sep(12, 8, 6, 8, 10, 12)
    for r in edge_tiers:
        t = r["trades"] or 0
        w = r["wins"] or 0
        wr = f"{w / t * 100:.0f}%" if t else "—"
        trow(
            r["tier"] or "?",
            str(t),
            str(w),
            wr,
            f"${r['avg_pnl']:+.2f}",
            f"${r['total_pnl']:+.2f}",
        )

    # ----- Side -----
    h2("Win Rate by Side")
    trow("Side", "Trades", "Wins", "Win %", "Total P&L")
    sep(6, 8, 6, 8, 12)
    for r in side_rows:
        t = r["trades"] or 0
        w = r["wins"] or 0
        wr = f"{w / t * 100:.0f}%" if t else "—"
        trow(r["side"] or "?", str(t), str(w), wr, f"${r['total_pnl']:+.2f}")

    # ----- Confidence -----
    h2("Win Rate by Confidence Multiplier")
    trow("Confidence", "Trades", "Wins", "Win %", "Total P&L")
    sep(12, 8, 6, 8, 12)
    for r in conf_rows:
        t = r["trades"] or 0
        w = r["wins"] or 0
        wr = f"{w / t * 100:.0f}%" if t else "—"
        mult = r["mult"]
        if mult == 1.0:
            label = "HIGH (1.0x)"
        elif mult == 0.5:
            label = "MED (0.5x)"
        else:
            label = f"{mult:.2f}x" if mult is not None else "?"
        trow(label, str(t), str(w), wr, f"${r['total_pnl']:+.2f}")

    # ----- Position size -----
    h2("Win Rate by Position Size")
    trow("Size Bucket", "Trades", "Wins", "Win %", "Total P&L")
    sep(12, 8, 6, 8, 12)
    for r in size_rows:
        t = r["trades"] or 0
        w = r["wins"] or 0
        wr = f"{w / t * 100:.0f}%" if t else "—"
        trow(r["bucket"] or "?", str(t), str(w), wr, f"${r['total_pnl']:+.2f}")

    # ----- Latency -----
    h2("Execution Latency")
    trow("Percentile", "Latency (ms)")
    sep(12, 14)
    trow("p50 (median)", f"{latency_p50:.0f}" if latency_p50 else "—")
    trow("p95", f"{latency_p95:.0f}" if latency_p95 else "—")
    trow("p99", f"{latency_p99:.0f}" if latency_p99 else "—")
    trow("Max", f"{max_latency:.0f}")
    trow("Mean", f"{avg_latency:.0f}")

    # ----- Skip reasons -----
    h2("Skip Reason Breakdown")
    trow("Reason", "Count", "% of skips")
    sep(35, 8, 12)
    for r in skip_reasons:
        pct = r["cnt"] / skips * 100 if skips else 0
        trow(r["reason"] or "unknown", str(r["cnt"]), f"{pct:.1f}%")

    # ----- Key findings -----
    h2("Key Findings")
    findings: list[str] = []

    if win_rate >= 60:
        findings.append(f"Win rate is strong at {win_rate:.1f}% (target: >55%).")
    elif win_rate >= 50:
        findings.append(
            f"Win rate is marginal at {win_rate:.1f}% — above breakeven but monitor closely."
        )
    else:
        findings.append(
            f"Win rate is below 50% ({win_rate:.1f}%) — strategy may not have a real edge."
        )

    if total_pnl > 0:
        findings.append(f"Net profitable: +${total_pnl:.2f} over {outcomes} trades.")
    else:
        findings.append(f"Net loss: ${total_pnl:.2f} over {outcomes} trades.")

    if profit_factor == float("inf"):
        findings.append("Profit factor: infinite (no losing trades recorded).")
    elif profit_factor >= 1.5:
        findings.append(f"Profit factor {profit_factor:.2f}x — strong risk/reward ratio.")
    elif profit_factor >= 1.0:
        findings.append(f"Profit factor {profit_factor:.2f}x — marginally positive.")
    else:
        findings.append(f"Profit factor {profit_factor:.2f}x — gross losses exceed gross profits.")

    if max_loss_streak >= 5:
        findings.append(
            f"Max loss streak of {max_loss_streak} — circuit breaker threshold should handle this."
        )
    else:
        findings.append(f"Max loss streak: {max_loss_streak} (acceptable).")

    if max_drawdown > 0:
        findings.append(f"Max drawdown: ${max_drawdown:.2f}.")

    if avg_latency < 100:
        p95_str = f"{latency_p95:.0f}" if latency_p95 else "?"
        findings.append(
            f"Execution latency healthy: {avg_latency:.0f}ms mean, {p95_str}ms p95."
        )
    else:
        findings.append(f"Execution latency elevated: {avg_latency:.0f}ms mean — investigate.")

    skip_pct = skips / total * 100 if total else 0
    findings.append(
        f"{skip_pct:.1f}% of signals were skipped ({skips:,} of {total:,} log rows)."
    )

    for finding in findings:
        lines.append(f"- {finding}")

    lines.append("\n---\n")
    lines.append("_Report generated by `scripts/run_analysis.py`_\n")

    report = "\n".join(lines)
    REPORT_PATH.write_text(report, encoding="utf-8")
    print(f"\nReport saved to: {REPORT_PATH}")

    # Print key findings to terminal
    print("\n" + "=" * 60)
    print("PAPER TRADING ANALYSIS — KEY METRICS")
    print("=" * 60)
    print(f"Trades:        {outcomes} (wins: {wins}, losses: {losses})")
    print(f"Win rate:      {win_rate:.1f}%")
    print(f"Total P&L:     ${total_pnl:+.2f}")
    if profit_factor == float("inf"):
        print("Profit factor: ∞")
    else:
        print(f"Profit factor: {profit_factor:.2f}x")
    print(f"Avg edge:      {avg_edge * 100:.1f}%")
    p50_str = f"{latency_p50:.0f}" if latency_p50 else "?"
    p95_str = f"{latency_p95:.0f}" if latency_p95 else "?"
    p99_str = f"{latency_p99:.0f}" if latency_p99 else "?"
    print(f"Latency p50/p95/p99: {p50_str}/{p95_str}/{p99_str} ms")
    print(f"Max drawdown:  ${max_drawdown:.2f}")
    print(f"Win streak:    {max_win_streak}  |  Loss streak: {max_loss_streak}")
    print(f"Skips:         {skips:,}")
    print("=" * 60)
    print("\nKey findings:")
    for finding in findings:
        print(f"  - {finding}")


if __name__ == "__main__":
    asyncio.run(run())
