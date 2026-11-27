#!/usr/bin/env python3
"""Trace lookup tool (Part D2).

Takes a trace_id and prints the exact context, parameters, and prompt hash
that produced that answer. Can read from traces.jsonl or from piped stdin.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable


def _iter_records(source_file: Path | None, use_stdin: bool = False) -> Iterable[dict[str, Any]]:
    """Yields parsed JSON records from file or stdin."""
    if use_stdin:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                if "trace_id" in data:
                    yield data
            except json.JSONDecodeError:
                continue
        return

    if source_file is None:
        candidates = [
            Path("traces/traces.jsonl"),
            Path("/traces/traces.jsonl"),
            Path("rahbar/traces/traces.jsonl"),
        ]
        for c in candidates:
            if c.exists():
                source_file = c
                break

    if source_file and source_file.exists():
        with open(source_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if "trace_id" in data:
                        yield data
                except json.JSONDecodeError:
                    continue


def format_trace(trace: dict[str, Any]) -> str:
    """Formats a trace record for readable terminal inspection."""
    t_id = trace.get("trace_id", "-")
    ts = trace.get("timestamp", "-")
    query = trace.get("query", "")
    rewritten = trace.get("rewritten_query")
    embed_model = trace.get("embed_model", "-")
    embed_ver = trace.get("embed_model_version", "-")
    collection = trace.get("collection", "-")
    p_hash = trace.get("prompt_hash", "None (cache hit or omitted)")
    llm_model = trace.get("llm_model", "-")
    temp = trace.get("temperature", "-")
    guardrail = trace.get("guardrail_action") or "None (Clean)"
    cache_hit = trace.get("cache_hit", False)
    ans_from_ctx = trace.get("answered_from_context", False)
    conf = trace.get("confidence", "-")
    resp = trace.get("response", "")
    chunks = trace.get("retrieved_chunks", [])
    filters = trace.get("filters_applied", {})
    citations = trace.get("citations", [])
    lat = trace.get("latency_ms", {})

    lines = [
        "=" * 68,
        f"TRACE RECORD: {t_id}",
        "=" * 68,
        f"Timestamp:        {ts}",
        f"Query:            {query}",
    ]
    if rewritten:
        lines.append(f"Rewritten Query:  {rewritten}")
    lines.extend([
        f"Collection:       {collection} (Embed Model: {embed_model} [{embed_ver}])",
        f"LLM Model:        {llm_model} (Temperature: {temp})",
        f"Prompt Hash:      {p_hash}",
        f"Guardrail Action: {guardrail}",
        f"Cache Hit:        {cache_hit}",
        f"Filters Applied:  {json.dumps(filters)}",
        "-" * 68,
        f"Retrieved Chunks ({len(chunks)}):",
    ])

    if not chunks:
        lines.append("  (No chunks retrieved)")
    else:
        for idx, ch in enumerate(chunks, start=1):
            cid = ch.get("chunk_id", "-")
            doc = ch.get("doc_id", "-")
            ver = ch.get("doc_version", "-")
            score = ch.get("score", 0.0)
            lines.append(f"  [{idx}] chunk={cid:<18} | doc={doc} (v:{ver}) | score={score:.4f}")

    lines.extend([
        "-" * 68,
        f"Answered From Context: {ans_from_ctx} | Confidence: {conf}",
        f"Response:\n  {resp}",
        "-" * 68,
        f"Citations ({len(citations)}):",
    ])

    if not citations:
        lines.append("  (No citations)")
    else:
        for c in citations:
            src = c.get("source", "-")
            sec = c.get("section", "-")
            pg = c.get("page", "-")
            lines.append(f"  * {src} | Section: {sec} | Page: {pg}")

    lines.extend([
        "-" * 68,
        "Stage Latencies (ms):",
        f"  - Embed:    {lat.get('embed', 0.0):>8.2f} ms",
        f"  - Retrieve: {lat.get('retrieve', 0.0):>8.2f} ms",
        f"  - Generate: {lat.get('generate', 0.0):>8.2f} ms",
        f"  - Total:    {lat.get('total', 0.0):>8.2f} ms",
        "=" * 68,
    ])

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Look up a trace record by trace_id (Part D2).")
    parser.add_argument("trace_id", help="The trace_id (or prefix) to search for.")
    parser.add_argument("--file", type=Path, default=None, help="Path to traces.jsonl file.")
    parser.add_argument("--stdin", action="store_true", help="Read traces from piped stdin.")
    parser.add_argument("--json", action="store_true", help="Print matching record as raw JSON.")
    args = parser.parse_args()

    target_id = args.trace_id.strip()
    match: dict[str, Any] | None = None

    for record in _iter_records(args.file, use_stdin=args.stdin):
        rec_id = str(record.get("trace_id", ""))
        if rec_id == target_id or rec_id.startswith(target_id):
            match = record
            break

    if not match:
        sys.stderr.write(f"Error: Trace ID '{target_id}' not found in traces log.\n")
        sys.exit(1)

    if args.json:
        print(json.dumps(match, indent=2))
    else:
        print(format_trace(match))


if __name__ == "__main__":
    main()
