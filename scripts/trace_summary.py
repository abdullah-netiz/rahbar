#!/usr/bin/env python3
"""Trace metrics summary script (Part D3).

Summarizes traces over a time window:
- Top-1 retrieval similarity distribution (min, mean, max, p50, p95)
- Abstention rate (answered_from_context == false / total)
- Cache hit rate (cache_hit == true / total)
- Stage latencies p50 & p95 (embed, retrieve, generate, total)
- Number of prompt injection attempts flagged
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _parse_ts(ts_str: str) -> float:
    """Parses ISO timestamp string to epoch seconds."""
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return dt.timestamp()
    except Exception:
        return 0.0


def _percentile(values: list[float], pct: float) -> float:
    """Calculates percentile (0..100) from sorted list."""
    if not values:
        return 0.0
    k = (len(values) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return values[int(k)]
    d0 = values[int(f)] * (c - k)
    d1 = values[int(c)] * (k - f)
    return d0 + d1


def load_traces(path: Path | None, window_seconds: float = 0.0) -> list[dict[str, Any]]:
    """Loads matching traces from file or default paths."""
    candidates = [
        path,
        Path("traces/traces.jsonl"),
        Path("/traces/traces.jsonl"),
        Path("rahbar/traces/traces.jsonl"),
    ]
    target: Path | None = None
    for c in candidates:
        if c and c.exists():
            target = c
            break

    if not target or not target.exists():
        return []

    records: list[dict[str, Any]] = []
    with open(target, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                if "trace_id" in data and "retrieved_chunks" in data:  # trace lines only, not warnings
                    records.append(data)
            except json.JSONDecodeError:
                continue

    if not records or window_seconds <= 0.0:
        return records

    # Window filter based on latest record or current time
    now_ts = max((_parse_ts(r.get("timestamp", "")) for r in records), default=datetime.now(timezone.utc).timestamp())
    min_ts = now_ts - window_seconds

    filtered = [r for r in records if _parse_ts(r.get("timestamp", "")) >= min_ts]
    return filtered


def compute_summary(records: list[dict[str, Any]], window_seconds: float = 0.0) -> dict[str, Any]:
    total = len(records)
    if total == 0:
        return {
            "total_queries": 0,
            "window_seconds": window_seconds,
            "message": "No trace records found in the specified window.",
        }

    cache_hits = sum(1 for r in records if r.get("cache_hit") is True)
    abstentions = sum(1 for r in records if r.get("answered_from_context") is False)
    injections = sum(1 for r in records if r.get("guardrail_action") is not None)

    # Top-1 similarity scores
    top1_scores: list[float] = []
    for r in records:
        chunks = r.get("retrieved_chunks", [])
        if chunks:
            top1_scores.append(float(chunks[0].get("score", 0.0)))
    top1_scores.sort()

    # Latencies
    lat_embed: list[float] = []
    lat_ret: list[float] = []
    lat_gen: list[float] = []
    lat_total: list[float] = []

    for r in records:
        lat = r.get("latency_ms", {})
        if "embed" in lat:
            lat_embed.append(float(lat["embed"]))
        if "retrieve" in lat:
            lat_ret.append(float(lat["retrieve"]))
        if "generate" in lat:
            lat_gen.append(float(lat["generate"]))
        if "total" in lat:
            lat_total.append(float(lat["total"]))

    lat_embed.sort()
    lat_ret.sort()
    lat_gen.sort()
    lat_total.sort()

    def stats(vals: list[float]) -> dict[str, float]:
        if not vals:
            return {"min": 0.0, "mean": 0.0, "max": 0.0, "p50": 0.0, "p95": 0.0}
        return {
            "min": round(min(vals), 2),
            "mean": round(sum(vals) / len(vals), 2),
            "max": round(max(vals), 2),
            "p50": round(_percentile(vals, 50), 2),
            "p95": round(_percentile(vals, 95), 2),
        }

    return {
        "total_queries": total,
        "window_seconds": window_seconds if window_seconds > 0 else "all_records",
        "cache_hits": cache_hits,
        "cache_hit_rate": round(cache_hits / total, 4),
        "abstentions": abstentions,
        "abstention_rate": round(abstentions / total, 4),
        "injections_flagged": injections,
        # How many queries were embedded by the pinned model vs. the hash fallback.
        "embed_backends": {
            b: sum(1 for r in records if r.get("embed_backend", "unknown") == b)
            for b in sorted({r.get("embed_backend", "unknown") for r in records})
        },
        "collections": sorted({str(r.get("collection")) for r in records}),
        "top1_similarity": {
            "count": len(top1_scores),
            "min": round(min(top1_scores), 4) if top1_scores else 0.0,
            "mean": round(sum(top1_scores) / len(top1_scores), 4) if top1_scores else 0.0,
            "max": round(max(top1_scores), 4) if top1_scores else 0.0,
            "p50": round(_percentile(top1_scores, 50), 4) if top1_scores else 0.0,
            "p95": round(_percentile(top1_scores, 95), 4) if top1_scores else 0.0,
        },
        "latencies_ms": {
            "embed": stats(lat_embed),
            "retrieve": stats(lat_ret),
            "generate": stats(lat_gen),
            "total": stats(lat_total),
        },
    }


def print_report(summary: dict[str, Any]) -> None:
    total = summary.get("total_queries", 0)
    print("=" * 68)
    print("RAHBAR RAGOps — Observability & Trace Metrics Summary (Part D3)")
    print("=" * 68)
    print(f"Total Queries Analyzed: {total}")
    print(f"Analysis Window:        {summary.get('window_seconds')} seconds")
    print(f"Cache Hit Rate:         {summary.get('cache_hit_rate', 0.0) * 100:.2f}% ({summary.get('cache_hits', 0)} / {total})")
    print(f"Abstention Rate:        {summary.get('abstention_rate', 0.0) * 100:.2f}% ({summary.get('abstentions', 0)} / {total})")
    print(f"Injection Attempts:     {summary.get('injections_flagged', 0)} flagged")
    print(f"Embedding Backends:     {summary.get('embed_backends', {})}")
    print(f"Collections Seen:       {summary.get('collections', [])}")
    print("-" * 68)

    t1 = summary.get("top1_similarity", {})
    print("Top-1 Retrieval Similarity Distribution:")
    print(f"  Min:  {t1.get('min', 0.0):.4f}  |  Mean: {t1.get('mean', 0.0):.4f}  |  Max:  {t1.get('max', 0.0):.4f}")
    print(f"  p50:  {t1.get('p50', 0.0):.4f}  |  p95:  {t1.get('p95', 0.0):.4f}")
    print("-" * 68)

    lat = summary.get("latencies_ms", {})
    print("Stage Latency Breakdown (ms):")
    print(f"  {'Stage':<12} | {'Mean':>8} | {'p50':>8} | {'p95':>8} | {'Max':>8}")
    print(f"  {'-'*12}-+-{'-'*8}-+-{'-'*8}-+-{'-'*8}-+-{'-'*8}")
    for stage in ["embed", "retrieve", "generate", "total"]:
        s = lat.get(stage, {})
        print(f"  {stage:<12} | {s.get('mean', 0.0):>8.2f} | {s.get('p50', 0.0):>8.2f} | {s.get('p95', 0.0):>8.2f} | {s.get('max', 0.0):>8.2f}")
    print("=" * 68)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Summarize query traces over a time window (Part D3).")
    parser.add_argument("--file", type=Path, default=None, help="Path to traces.jsonl file.")
    parser.add_argument("--window", type=float, default=0.0, help="Time window in seconds (e.g. 3600 for 1 hour). 0 = all.")
    parser.add_argument("--output", type=Path, default=None, help="Optional path to write JSON summary.")
    args = parser.parse_args()

    records = load_traces(args.file, window_seconds=args.window)
    summary = compute_summary(records, window_seconds=args.window)

    print_report(summary)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
        print(f"\nWrote summary JSON to {args.output}")


if __name__ == "__main__":
    main()
