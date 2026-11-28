#!/usr/bin/env python3
"""Release Gate Engine (Assignment 03 Part C2).

Compares a candidate pipeline evaluation against the baseline across all 3 levels
and enforces thresholds defined in eval/gate_thresholds.yaml or ConfigMap:
- recall@5 drop <= max_recall5_drop
- citation_validity >= min_citation_validity
- abstention_correctness >= min_abstention_correctness
- latency p95 <= max_p95_latency_ms

Exits 0 on PASS, exits 1 on FAIL.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml


def load_json(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        sys.exit(f"File not found: {path}")
    return json.loads(p.read_text(encoding="utf-8"))


def load_thresholds(path: str | Path | None = None) -> dict[str, Any]:
    thresholds: dict[str, Any] = {}
    if path:
        p = Path(path)
        if p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            thresholds = data.get("release_gate", {})
        elif isinstance(path, str) and not path.endswith((".yaml", ".yml")):
            # In case path was passed as something else
            pass
        else:
            # File specified explicitly but does not exist
            sys.exit(f"Thresholds file not found: {path}")

    # Environment variable overrides (from ConfigMap in Kubernetes or CI)
    if "MAX_RECALL5_DROP" in os.environ:
        try:
            thresholds["max_recall5_drop"] = float(os.environ["MAX_RECALL5_DROP"])
        except ValueError:
            pass
    if "MIN_RECALL5" in os.environ:
        try:
            thresholds["min_recall5"] = float(os.environ["MIN_RECALL5"])
        except ValueError:
            pass
    if "MIN_CITATION_VALIDITY" in os.environ:
        try:
            thresholds["min_citation_validity"] = float(os.environ["MIN_CITATION_VALIDITY"])
        except ValueError:
            pass
    if "MIN_ABSTENTION" in os.environ:
        try:
            thresholds["min_abstention_correctness"] = float(os.environ["MIN_ABSTENTION"])
        except ValueError:
            pass
    if "MIN_ABSTENTION_CORRECTNESS" in os.environ:
        try:
            thresholds["min_abstention_correctness"] = float(os.environ["MIN_ABSTENTION_CORRECTNESS"])
        except ValueError:
            pass
    if "MAX_P95_LATENCY_MS" in os.environ:
        try:
            thresholds["max_p95_latency_ms"] = float(os.environ["MAX_P95_LATENCY_MS"])
        except ValueError:
            pass
    if "MIN_FAITHFULNESS" in os.environ:
        try:
            thresholds["min_faithfulness"] = float(os.environ["MIN_FAITHFULNESS"])
        except ValueError:
            pass

    return thresholds


def evaluate_gate(
    candidate: dict[str, Any],
    baseline: dict[str, Any],
    thresholds: dict[str, Any],
) -> tuple[bool, list[dict[str, Any]]]:
    """Evaluate candidate vs baseline across gate rules."""
    c_retrieval = candidate.get("component_level", {}).get("baseline_metrics", {})
    b_retrieval = baseline.get("component_level", {}).get("baseline_metrics", {})

    c_e2e = candidate.get("end_to_end_level", {})
    b_e2e = baseline.get("end_to_end_level", {})

    checks = []

    # Rule 1: recall@5 drop
    c_recall5 = c_retrieval.get("recall@5", 0.0)
    b_recall5 = b_retrieval.get("recall@5", 0.0)
    max_drop = thresholds.get("max_recall5_drop", 0.02)
    recall_drop = b_recall5 - c_recall5
    passed_recall_drop = recall_drop <= max_drop
    checks.append({
        "rule": "recall@5 maximum drop",
        "baseline": b_recall5,
        "candidate": c_recall5,
        "observed_drop": round(recall_drop, 4),
        "allowed_drop": max_drop,
        "passed": passed_recall_drop,
        "detail": f"Drop of {recall_drop:+.4f} (Allowed: <= {max_drop})",
    })

    # Rule 1b: recall@5 absolute floor (if configured)
    if "min_recall5" in thresholds:
        min_rec5 = thresholds["min_recall5"]
        passed_min_rec5 = c_recall5 >= min_rec5
        checks.append({
            "rule": "recall@5 absolute minimum",
            "baseline": b_recall5,
            "candidate": c_recall5,
            "required_min": min_rec5,
            "passed": passed_min_rec5,
            "detail": f"Observed {c_recall5:.4f} (Required: >= {min_rec5:.4f})",
        })

    # Rule 2: Citation Grounding Validity
    c_cites = c_e2e.get("citation_validity", 0.0)
    min_cites = thresholds.get("min_citation_validity", 0.95)
    passed_cites = c_cites >= min_cites
    checks.append({
        "rule": "Citation grounding validity",
        "baseline": b_e2e.get("citation_validity", 0.0),
        "candidate": c_cites,
        "required_min": min_cites,
        "passed": passed_cites,
        "detail": f"Observed {c_cites:.2%} (Required: >= {min_cites:.0%})",
    })

    # Rule 3: Abstention Correctness
    c_abstain = c_e2e.get("abstention_correctness", 0.0)
    min_abstain = thresholds.get("min_abstention_correctness", 1.0)
    passed_abstain = c_abstain >= min_abstain
    checks.append({
        "rule": "Honest abstention correctness",
        "baseline": b_e2e.get("abstention_correctness", 0.0),
        "candidate": c_abstain,
        "required_min": min_abstain,
        "passed": passed_abstain,
        "detail": f"Observed {c_abstain:.2%} (Required: >= {min_abstain:.0%})",
    })

    # Rule 4: p95 Latency SLA
    c_p95 = c_e2e.get("latency_p95_ms", 0.0)
    max_p95 = thresholds.get("max_p95_latency_ms", 150.0)
    passed_p95 = c_p95 <= max_p95
    checks.append({
        "rule": "p95 Latency SLA",
        "baseline": b_e2e.get("latency_p95_ms", 0.0),
        "candidate": c_p95,
        "allowed_max": max_p95,
        "passed": passed_p95,
        "detail": f"Observed {c_p95:.2f}ms (Allowed: <= {max_p95:.1f}ms)",
    })

    # Rule 5: Faithfulness floor
    c_faith = c_e2e.get("mean_faithfulness", 0.0)
    min_faith = thresholds.get("min_faithfulness", 0.50)
    passed_faith = c_faith >= min_faith
    checks.append({
        "rule": "Faithfulness floor",
        "baseline": b_e2e.get("mean_faithfulness", 0.0),
        "candidate": c_faith,
        "required_min": min_faith,
        "passed": passed_faith,
        "detail": f"Observed {c_faith:.2%} (Required: >= {min_faith:.0%})",
    })

    all_passed = all(c["passed"] for c in checks)
    return all_passed, checks


def print_gate_report(candidate_path: str, baseline_path: str, all_passed: bool, checks: list[dict[str, Any]]) -> None:
    print("\n" + "=" * 78)
    print("                RAHBAR RAGOps: RELEASE GATE VERIFICATION")
    print("=" * 78)
    print(f"Candidate:  {candidate_path}")
    print(f"Baseline:   {baseline_path}")
    status_str = "\033[92mPASS (RELEASE PERMITTED)\033[0m" if all_passed else "\033[91mFAIL (RELEASE BLOCKED)\033[0m"
    print(f"Decision:   {status_str}")
    print("-" * 78)
    print(f"{'Rule Description':<32} {'Baseline':<10} {'Candidate':<10} {'Status':<8} Detail")
    print(f"{'----------------':<32} {'--------':<10} {'---------':<10} {'------':<8} ------")

    for c in checks:
        mark = "✓ PASS" if c["passed"] else "✗ FAIL"
        b_val = f"{c.get('baseline', 0):.4f}" if isinstance(c.get("baseline"), float) else str(c.get("baseline"))
        c_val = f"{c.get('candidate', 0):.4f}" if isinstance(c.get("candidate"), float) else str(c.get("candidate"))
        print(f"{c['rule']:<32} {b_val:<10} {c_val:<10} {mark:<8} {c['detail']}")

    print("=" * 78 + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate candidate release against baseline.")
    parser.add_argument("--candidate", default="eval/results/ragops_eval_latest.json", help="Candidate eval JSON")
    parser.add_argument("--baseline", default="eval/results/baseline_ragops.json", help="Baseline eval JSON")
    parser.add_argument("--thresholds", default="eval/gate_thresholds.yaml", help="Gate thresholds YAML")
    args = parser.parse_args()

    candidate = load_json(args.candidate)
    baseline = load_json(args.baseline)
    thresholds = load_thresholds(args.thresholds)

    all_passed, checks = evaluate_gate(candidate, baseline, thresholds)
    print_gate_report(args.candidate, args.baseline, all_passed, checks)

    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
