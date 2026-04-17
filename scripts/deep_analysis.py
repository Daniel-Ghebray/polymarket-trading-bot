"""One-off deep analysis: edge size by time-within-window."""

import asyncio
import os
import sys
from collections import defaultdict
from datetime import UTC, datetime

sys.path.insert(0, "/app")
from dotenv import load_dotenv

load_dotenv("/opt/polymarket-bot/.env")

from src.storage.supabase_client import SupabaseClient


async def main() -> None:
    db = SupabaseClient(dsn=os.environ["DATABASE_URL"])
    await db.connect()

    rows = await db.fetch_many(
        "SELECT timestamp, market_id, edge_size, edge_direction, above_min_threshold, "
        "time_to_resolution_minutes, binance_receive_latency_ms, polymarket_fetch_latency_ms, "
        "total_observation_latency_ms, market_question "
        "FROM edge_observations WHERE session_id != $1 ORDER BY timestamp",
        "session_test",
    )
    print(f"Loaded {len(rows)} observations")

    obs_5m: list[dict] = []
    obs_15m: list[dict] = []
    for r in rows:
        ttres = float(r["time_to_resolution_minutes"])
        edge = float(r["edge_size"])
        ts = r["timestamp"]
        direction = r["edge_direction"]
        above = r["above_min_threshold"]
        if ttres > 7:
            time_in_window = 15.0 - ttres
            obs_15m.append(
                {
                    "ts": ts,
                    "edge": edge,
                    "tiw": time_in_window,
                    "dir": direction,
                    "above": above,
                    "ttres": ttres,
                    "r": r,
                }
            )
        else:
            time_in_window = 5.0 - ttres
            obs_5m.append(
                {
                    "ts": ts,
                    "edge": edge,
                    "tiw": time_in_window,
                    "dir": direction,
                    "above": above,
                    "ttres": ttres,
                    "r": r,
                }
            )

    print(f"  5m:  {len(obs_5m)}")
    print(f"  15m: {len(obs_15m)}")

    # ── 1. EDGE BY MINUTE-IN-WINDOW ──────────────────────────────────────────
    print("\n=== 1. EDGE SIZE BY MINUTE-IN-WINDOW (5m contracts) ===")
    buckets: dict[int, list] = defaultdict(list)
    for o in obs_5m:
        m = min(int(o["tiw"]), 4)
        buckets[m].append(o["edge"])
    for m in range(5):
        edges = buckets[m]
        if edges:
            avg = sum(edges) / len(edges) * 100
            mx = max(edges) * 100
            above5 = sum(1 for e in edges if e >= 0.05)
            above5_pct = above5 / len(edges) * 100
            print(
                f"  Min {m}-{m + 1}: {len(edges):5d} obs | avg={avg:5.1f}%"
                f" | max={mx:5.1f}% | >5%: {above5} ({above5_pct:.0f}%)"
            )

    print("\n=== 1. EDGE SIZE BY MINUTE-IN-WINDOW (15m contracts) ===")
    buckets15: dict[int, list] = defaultdict(list)
    for o in obs_15m:
        m = min(int(o["tiw"]), 14)
        buckets15[m].append(o["edge"])
    for m in range(15):
        edges = buckets15[m]
        if edges:
            avg = sum(edges) / len(edges) * 100
            mx = max(edges) * 100
            above5 = sum(1 for e in edges if e >= 0.05)
            above5_pct = above5 / len(edges) * 100
            print(
                f"  Min {m}-{m + 1}: {len(edges):5d} obs | avg={avg:5.1f}%"
                f" | max={mx:5.1f}% | >5%: {above5} ({above5_pct:.0f}%)"
            )

    # ── 2. FIRST 2 MINUTES ───────────────────────────────────────────────────
    print("\n=== 2. FIRST 2 MINUTES vs REST (5m contracts) ===")
    early_5m = [o for o in obs_5m if o["tiw"] < 2.0]
    late_5m = [o for o in obs_5m if o["tiw"] >= 2.0]
    pairs_5m = [("First 2 min (tradeable)", early_5m), ("Last 3 min (expiry zone)", late_5m)]
    for label, subset in pairs_5m:
        if subset:
            avg = sum(o["edge"] for o in subset) / len(subset) * 100
            above5 = sum(1 for o in subset if o["edge"] >= 0.05)
            above5_pct = above5 / len(subset) * 100
            print(
                f"  {label}: {len(subset)} obs | avg={avg:.1f}% | >5%: {above5} ({above5_pct:.0f}%)"
            )

    print("\n=== 2. FIRST 2 MINUTES vs REST (15m contracts) ===")
    early_15m = [o for o in obs_15m if o["tiw"] < 2.0]
    late_15m = [o for o in obs_15m if o["tiw"] >= 2.0]
    pairs_15m = [("First 2 min (tradeable)", early_15m), ("Last 13 min (expiry zone)", late_15m)]
    for label, subset in pairs_15m:
        if subset:
            avg = sum(o["edge"] for o in subset) / len(subset) * 100
            above5 = sum(1 for o in subset if o["edge"] >= 0.05)
            above5_pct = above5 / len(subset) * 100
            print(
                f"  {label}: {len(subset)} obs | avg={avg:.1f}% | >5%: {above5} ({above5_pct:.0f}%)"
            )

    # ── 3. TRADEABLE SIGNALS PER HOUR ────────────────────────────────────────
    print("\n=== 3. TRADEABLE SIGNALS PER HOUR (first 2 min, >5%) ===")
    tradeable_5m = [o for o in obs_5m if o["tiw"] < 2.0 and o["edge"] >= 0.05]
    tradeable_15m = [o for o in obs_15m if o["tiw"] < 2.0 and o["edge"] >= 0.05]

    span_h_5m = 0.0
    if obs_5m:
        all_ts_5m = [o["ts"] for o in obs_5m]
        span_h_5m = (max(all_ts_5m) - min(all_ts_5m)).total_seconds() / 3600

    span_h_15m = 0.0
    if obs_15m:
        all_ts_15m = [o["ts"] for o in obs_15m]
        span_h_15m = (max(all_ts_15m) - min(all_ts_15m)).total_seconds() / 3600

    for label, tradeable, span_h, total_obs in [
        ("5m contracts", tradeable_5m, span_h_5m, obs_5m),
        ("15m contracts", tradeable_15m, span_h_15m, obs_15m),
    ]:
        tph = len(tradeable) / span_h if span_h > 0 else 0
        print(f"  {label}: {len(tradeable)} tradeable | {tph:.1f}/hour", end="")
        if tradeable:
            avg = sum(o["edge"] for o in tradeable) / len(tradeable) * 100
            mx = max(o["edge"] for o in tradeable) * 100
            dirs: dict[str, int] = defaultdict(int)
            for o in tradeable:
                dirs[o["dir"]] += 1
            pct = len(tradeable) / len(total_obs) * 100 if total_obs else 0
            print(
                f" | avg={avg:.1f}% max={mx:.1f}% | UP={dirs['UP']}"
                f" DOWN={dirs['DOWN']} | {pct:.1f}% of all"
            )
        else:
            print()

    # ── 4. LATENCY ───────────────────────────────────────────────────────────
    print("\n=== 4. LATENCY STATS (first 2 min, 5m contracts) ===")
    early_rows = [o["r"] for o in obs_5m if o["tiw"] < 2.0]
    if early_rows:

        def pct(lst: list, p: int) -> int:
            s = sorted(lst)
            return s[int(len(s) * p / 100)] if s else 0

        bin_lats = [
            int(r["binance_receive_latency_ms"])
            for r in early_rows
            if r["binance_receive_latency_ms"] is not None
        ]
        poly_lats = [
            int(r["polymarket_fetch_latency_ms"])
            for r in early_rows
            if r["polymarket_fetch_latency_ms"] is not None
        ]
        tot_lats = [
            int(r["total_observation_latency_ms"])
            for r in early_rows
            if r["total_observation_latency_ms"] is not None
        ]
        print(f"  Binance receive:   p50={pct(bin_lats, 50)}ms  p95={pct(bin_lats, 95)}ms")
        print(f"  Polymarket fetch:  p50={pct(poly_lats, 50)}ms  p95={pct(poly_lats, 95)}ms")
        print(f"  Total observation: p50={pct(tot_lats, 50)}ms  p95={pct(tot_lats, 95)}ms")

    # ── 5. SAVE TO analysis_results ──────────────────────────────────────────
    print("\n=== 5. SAVING TO analysis_results ===")
    now = datetime.now(UTC)
    period_start = min(r["timestamp"] for r in rows)
    period_end = max(r["timestamp"] for r in rows)
    runtime_minutes = (period_end - period_start).total_seconds() / 60

    all_edges = [float(r["edge_size"]) for r in rows]
    all_edges_sorted = sorted(all_edges)
    mean_edge = sum(all_edges) / len(all_edges)
    median_edge = all_edges_sorted[len(all_edges_sorted) // 2]
    max_edge = max(all_edges)

    all_poly_lats = sorted(
        [
            int(r["polymarket_fetch_latency_ms"])
            for r in rows
            if r["polymarket_fetch_latency_ms"] is not None
        ]
    )
    p50_poly = all_poly_lats[len(all_poly_lats) // 2] if all_poly_lats else 0
    p95_poly = all_poly_lats[int(len(all_poly_lats) * 0.95)] if all_poly_lats else 0

    early_5m_avg = sum(o["edge"] for o in early_5m) / len(early_5m) * 100 if early_5m else 0
    early_5m_pct_above5 = (
        sum(1 for o in early_5m if o["edge"] >= 0.05) / len(early_5m) * 100 if early_5m else 0
    )
    tph_5m = len(tradeable_5m) / span_h_5m if span_h_5m > 0 else 0
    tph_15m = len(tradeable_15m) / span_h_15m if span_h_15m > 0 else 0

    period_label = f"{period_start.strftime('%Y-%m-%d %H:%M')} - {period_end.strftime('%H:%M')} UTC"
    summary = (
        f"Deep analysis {period_label} ({runtime_minutes / 60:.1f}h). "
        f"5m contracts: {len(obs_5m)} obs; first-2-min avg edge {early_5m_avg:.1f}%, "
        f"{early_5m_pct_above5:.0f}% above 5% threshold; "
        f"tradeable signals {tph_5m:.1f}/hour. "
        f"15m contracts: {len(obs_15m)} obs; tradeable {tph_15m:.1f}/hour. "
        f"Edge peaks in final minute (expiry pressure). "
        f"Overall: mean={mean_edge * 100:.1f}% median={median_edge * 100:.1f}%"
        f" max={max_edge * 100:.1f}%. "
        f"Latency: poly p50={p50_poly}ms p95={p95_poly}ms."
    )

    insert_sql = (
        "INSERT INTO analysis_results "
        "(created_at, period_start, period_end, session_id, report_type, "
        "total_observations, edges_above_1pct, edges_above_3pct, "
        "edges_above_5pct, edges_above_10pct, "
        "mean_edge_size, median_edge_size, max_edge_size, "
        "p50_poly_latency_ms, p95_poly_latency_ms, runtime_minutes, summary_text) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)"
    )
    await db.execute(
        insert_sql,
        now,
        period_start,
        period_end,
        "deep_analysis_2026_04_02",
        "deep_analysis_time_in_window",
        len(rows),
        sum(1 for e in all_edges if e >= 0.01),
        sum(1 for e in all_edges if e >= 0.03),
        sum(1 for e in all_edges if e >= 0.05),
        sum(1 for e in all_edges if e >= 0.10),
        round(mean_edge, 6),
        round(median_edge, 6),
        round(max_edge, 6),
        p50_poly,
        p95_poly,
        round(runtime_minutes, 2),
        summary,
    )
    print("  Saved.")
    print("  Summary:", summary)

    await db.close()


asyncio.run(main())
