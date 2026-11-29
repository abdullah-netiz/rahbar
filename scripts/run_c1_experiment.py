#!/usr/bin/env python3
"""C1 Experiment Runner: produce a passing and a failing candidate evaluation.

Usage (with live API running):
    python scripts/run_c1_experiment.py --api-url http://localhost:8000

Usage (stub mode, offline):
    python scripts/run_c1_experiment.py

The experiment:
  - Baseline:  TOP_K=5 (or whatever RAHBAR_TOP_K is currently set to).
  - Candidate A (failing): TOP_K=1 → recall@5 drops below threshold → gate FAILS.
  - Candidate B (passing): TOP_K=5 → recall@5 within threshold → gate PASSES.

Both candidates are saved to eval/results/candidate_{failing,passing}.json.
Run `python eval/release_gate.py` afterwards to verify gate decisions.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "api"))

from eval.run_ragops_eval import execute_full_suite  # noqa: E402


def run_experiment(api_url: str | None, top_k: int, golden_path: str) -> dict:
    """Run the full eval suite with a given TOP_K, return result dict."""
    env_backup = os.environ.get("TOP_K")
    os.environ["TOP_K"] = str(top_k)
    try:
        result = execute_full_suite(golden_path=golden_path, api_url=api_url)
    finally:
        if env_backup is None:
            os.environ.pop("TOP_K", None)
        else:
            os.environ["TOP_K"] = env_backup
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="C1 Experiment: produce failing & passing candidates.")
    parser.add_argument("--api-url", default=None, help="Live API base URL (uses stubs if omitted)")
    parser.add_argument("--golden", default="eval/golden.jsonl")
    parser.add_argument("--output-dir", default="eval/results")
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    print("=" * 70)
    print("C1 EXPERIMENT: TOP_K=1 (FAILING candidate)")
    print("=" * 70)
    failing = run_experiment(args.api_url, top_k=1, golden_path=args.golden)
    failing["timestamp"] = timestamp
    failing["experiment"] = {"top_k": 1, "expected_gate": "FAIL", "reason": "recall@5 drops below threshold at k=1"}

    fail_path = out_dir / "candidate_failing.json"
    fail_path.write_text(json.dumps(failing, indent=2), encoding="utf-8")
    print(f"→ Failing candidate written: {fail_path}")

    c2 = failing.get("component_level", {}).get("baseline_metrics", {})
    print(f"  recall@3={c2.get('recall@3')}, recall@5={c2.get('recall@5')}")

    print("\n" + "=" * 70)
    print("C1 EXPERIMENT: TOP_K=5 (PASSING candidate)")
    print("=" * 70)
    passing = run_experiment(args.api_url, top_k=5, golden_path=args.golden)
    passing["timestamp"] = timestamp
    passing["experiment"] = {"top_k": 5, "expected_gate": "PASS", "reason": "recall@5 within threshold at k=5"}

    pass_path = out_dir / "candidate_passing.json"
    pass_path.write_text(json.dumps(passing, indent=2), encoding="utf-8")
    print(f"→ Passing candidate written: {pass_path}")

    c5 = passing.get("component_level", {}).get("baseline_metrics", {})
    print(f"  recall@3={c5.get('recall@3')}, recall@5={c5.get('recall@5')}")

    print("\nRun the gate against each candidate:")
    print("  python eval/release_gate.py --candidate eval/results/candidate_failing.json")
    print("  python eval/release_gate.py --candidate eval/results/candidate_passing.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
