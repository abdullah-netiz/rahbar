"""Unit tests for C2 Release Gate Engine (eval/release_gate.py)."""

from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


from eval.release_gate import evaluate_gate  # noqa: E402


def test_release_gate_permits_healthy_candidate() -> None:
    baseline = {
        "component_level": {"baseline_metrics": {"recall@5": 0.80}},
        "end_to_end_level": {
            "citation_validity": 0.98,
            "abstention_correctness": 1.0,
            "latency_p95_ms": 25.0,
            "mean_faithfulness": 0.85,
        },
    }
    candidate = {
        "component_level": {"baseline_metrics": {"recall@5": 0.81}},
        "end_to_end_level": {
            "citation_validity": 0.99,
            "abstention_correctness": 1.0,
            "latency_p95_ms": 22.0,
            "mean_faithfulness": 0.80,
        },
    }
    thresholds = {
        "max_recall5_drop": 0.02,
        "min_citation_validity": 0.95,
        "min_abstention_correctness": 1.0,
        "max_p95_latency_ms": 100.0,
        "min_faithfulness": 0.50,
    }

    passed, checks = evaluate_gate(candidate, baseline, thresholds)
    assert passed is True
    assert all(c["passed"] for c in checks)


def test_release_gate_blocks_candidate_with_degraded_recall() -> None:
    baseline = {
        "component_level": {"baseline_metrics": {"recall@5": 0.80}},
        "end_to_end_level": {
            "citation_validity": 0.98,
            "abstention_correctness": 1.0,
            "latency_p95_ms": 25.0,
            "mean_faithfulness": 0.85,
        },
    }
    # Severe drop of 0.15 (threshold allows <= 0.02)
    candidate = {
        "component_level": {"baseline_metrics": {"recall@5": 0.65}},
        "end_to_end_level": {
            "citation_validity": 0.98,
            "abstention_correctness": 1.0,
            "latency_p95_ms": 25.0,
            "mean_faithfulness": 0.85,
        },
    }
    thresholds = {
        "max_recall5_drop": 0.02,
        "min_citation_validity": 0.95,
        "min_abstention_correctness": 1.0,
        "max_p95_latency_ms": 100.0,
        "min_faithfulness": 0.50,
    }

    passed, checks = evaluate_gate(candidate, baseline, thresholds)
    assert passed is False
    failing_rule = next(c for c in checks if not c["passed"])
    assert "recall@5" in failing_rule["rule"]


def test_release_gate_blocks_candidate_violating_latency_sla() -> None:
    baseline = {
        "component_level": {"baseline_metrics": {"recall@5": 0.80}},
        "end_to_end_level": {
            "citation_validity": 0.98,
            "abstention_correctness": 1.0,
            "latency_p95_ms": 25.0,
            "mean_faithfulness": 0.85,
        },
    }
    candidate = {
        "component_level": {"baseline_metrics": {"recall@5": 0.80}},
        "end_to_end_level": {
            "citation_validity": 0.98,
            "abstention_correctness": 1.0,
            "latency_p95_ms": 250.0,  # Violates 100ms threshold
            "mean_faithfulness": 0.85,
        },
    }
    thresholds = {
        "max_recall5_drop": 0.02,
        "min_citation_validity": 0.95,
        "min_abstention_correctness": 1.0,
        "max_p95_latency_ms": 100.0,
        "min_faithfulness": 0.50,
    }

    passed, checks = evaluate_gate(candidate, baseline, thresholds)
    assert passed is False
    assert any("Latency" in c["rule"] and not c["passed"] for c in checks)


def test_release_gate_blocks_unfaithful_candidate() -> None:
    baseline = {
        "component_level": {"baseline_metrics": {"recall@5": 0.80}},
        "end_to_end_level": {
            "citation_validity": 0.98,
            "abstention_correctness": 1.0,
            "latency_p95_ms": 25.0,
            "mean_faithfulness": 0.85,
        },
    }
    candidate = {
        "component_level": {"baseline_metrics": {"recall@5": 0.80}},
        "end_to_end_level": {
            "citation_validity": 0.98,
            "abstention_correctness": 1.0,
            "latency_p95_ms": 25.0,
            "mean_faithfulness": 0.20,  # Below 0.50 floor
        },
    }
    thresholds = {
        "max_recall5_drop": 0.02,
        "min_citation_validity": 0.95,
        "min_abstention_correctness": 1.0,
        "max_p95_latency_ms": 100.0,
        "min_faithfulness": 0.50,
    }

    passed, checks = evaluate_gate(candidate, baseline, thresholds)
    assert passed is False
    assert any("Faithfulness" in c["rule"] and not c["passed"] for c in checks)
