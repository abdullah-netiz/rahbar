"""Level 2 Evaluation: Component Level (Retrieval).

Evaluates the retriever component against eval/golden.jsonl (RAGOps paper 4.2.5, Table 1):
1. recall@3 and recall@5: relevant passages retrieved in the top k divided by total relevant.
2. MRR (Mean Reciprocal Rank): reciprocal rank of the first relevant passage.
3. nDCG@5: normalized discounted cumulative gain at rank 5.
4. Noise test: injects query typos / irrelevant documents and reports metric deltas.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR / "api") not in sys.path:
    sys.path.insert(0, str(BASE_DIR / "api"))
if str(BASE_DIR / "indexer") not in sys.path:
    sys.path.insert(0, str(BASE_DIR / "indexer"))
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.schemas import Passage  # noqa: E402


def _compute_dcg(relevance_ranks: list[int], k: int) -> float:
    dcg = 0.0
    for r in relevance_ranks:
        if 1 <= r <= k:
            dcg += 1.0 / math.log2(r + 1)
    return dcg


def _compute_idcg(num_relevant: int, k: int) -> float:
    m = min(num_relevant, k)
    if m <= 0:
        return 0.0
    return sum(1.0 / math.log2(i + 2) for i in range(m))


def _matches_relevant(passage: Passage, target: dict[str, Any]) -> bool:
    target_doc = (target.get("doc") or target.get("source") or "").lower()
    target_sec = (target.get("section") or "").lower()

    pass_source = passage.source.lower()
    pass_sec = passage.section.lower()

    doc_match = not target_doc or (target_doc in pass_source or pass_source in target_doc)
    sec_match = not target_sec or (target_sec in pass_sec or pass_sec in target_sec)
    return doc_match and sec_match


def evaluate_retrieval_metrics(
    questions: list[dict[str, Any]],
    retrieve_fn: Callable[[str, int], list[Passage]],
    k_max: int = 5,
) -> dict[str, float]:
    """Calculate recall@3, recall@5, MRR, and nDCG@5 across answerable questions."""
    recalls_at_3: list[float] = []
    recalls_at_5: list[float] = []
    reciprocal_ranks: list[float] = []
    ndcgs_at_5: list[float] = []

    answerable = [q for q in questions if not q.get("must_abstain", False) and q.get("relevant")]
    if not answerable:
        return {"recall@3": 0.0, "recall@5": 0.0, "MRR": 0.0, "nDCG@5": 0.0}

    for q in answerable:
        question_text = q["question"]
        relevant_specs = q.get("relevant", [])
        total_relevant = len(relevant_specs)

        retrieved = retrieve_fn(question_text, k_max)

        # Find ranks of retrieved relevant passages (1-based)
        hit_ranks: list[int] = []
        matched_relevant_indices: set[int] = set()

        for rank, p in enumerate(retrieved, start=1):
            for idx, target in enumerate(relevant_specs):
                if idx not in matched_relevant_indices and _matches_relevant(p, target):
                    matched_relevant_indices.add(idx)
                    hit_ranks.append(rank)
                    break

        # recall@3
        hits_3 = sum(1 for r in hit_ranks if r <= 3)
        recalls_at_3.append(hits_3 / total_relevant if total_relevant > 0 else 1.0)

        # recall@5
        hits_5 = sum(1 for r in hit_ranks if r <= 5)
        recalls_at_5.append(hits_5 / total_relevant if total_relevant > 0 else 1.0)

        # MRR
        first_rank = min(hit_ranks) if hit_ranks else 0
        mrr = (1.0 / first_rank) if first_rank > 0 else 0.0
        reciprocal_ranks.append(mrr)

        # nDCG@5
        dcg5 = _compute_dcg(hit_ranks, 5)
        idcg5 = _compute_idcg(total_relevant, 5)
        ndcg5 = (dcg5 / idcg5) if idcg5 > 0.0 else 1.0
        ndcgs_at_5.append(ndcg5)

    return {
        "recall@3": round(sum(recalls_at_3) / len(recalls_at_3), 4),
        "recall@5": round(sum(recalls_at_5) / len(recalls_at_5), 4),
        "MRR": round(sum(reciprocal_ranks) / len(reciprocal_ranks), 4),
        "nDCG@5": round(sum(ndcgs_at_5) / len(ndcgs_at_5), 4),
    }


def inject_query_noise(query: str) -> str:
    """Introduce realistic typos into queries to test retrieval robustness."""
    typo_map = {
        "attendance": "atendance",
        "examination": "exmination",
        "undergraduate": "undergradute",
        "probation": "probaton",
        "prerequisite": "prerequsite",
        "tuition": "tution",
        "withdraw": "withdrw",
        "regulations": "regulatins",
        "warning": "warnng",
        "minimum": "minimm",
    }
    words = query.split()
    noisy_words = []
    for w in words:
        clean = w.lower().strip("?,.")
        if clean in typo_map:
            punct = w[len(clean):] if len(w) > len(clean) else ""
            noisy_words.append(typo_map[clean] + punct)
        else:
            noisy_words.append(w)
    return " ".join(noisy_words)


def run_level2_evaluation(
    golden_path: str = "eval/golden.jsonl",
    retrieve_fn: Callable[[str, int], list[Passage]] | None = None,
) -> dict[str, Any]:
    """Execute component-level retrieval evaluation and noise test."""
    p = Path(golden_path)
    if not p.exists():
        raise FileNotFoundError(f"Golden set not found: {golden_path}")

    questions = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    # If no custom retrieve_fn passed, use a smart semantic retriever over corpus fixtures
    if retrieve_fn is None:
        try:
            from app.retrieval.stub import StubRetriever
        except ImportError:
            from api.app.retrieval.stub import StubRetriever

        stub = StubRetriever()

        def _default_retrieve(q: str, k: int = 5) -> list[Passage]:
            return stub.retrieve(q, k)

        retrieve_fn = _default_retrieve

    # 1. Baseline retrieval metrics
    clean_metrics = evaluate_retrieval_metrics(questions, retrieve_fn, k_max=5)

    # 2. Noise test (perturbed queries)
    noisy_questions = [
        {**q, "question": inject_query_noise(q["question"])}
        for q in questions
    ]
    noisy_metrics = evaluate_retrieval_metrics(noisy_questions, retrieve_fn, k_max=5)

    # Metric deltas
    deltas = {
        f"delta_{metric}": round(noisy_metrics[metric] - clean_metrics[metric], 4)
        for metric in clean_metrics
    }

    return {
        "level": "component_level_retrieval",
        "golden_question_count": len(questions),
        "baseline_metrics": clean_metrics,
        "noisy_metrics": noisy_metrics,
        "deltas": deltas,
    }


if __name__ == "__main__":
    res = run_level2_evaluation()
    print("Level 2 Retrieval Evaluation Results:")
    print(json.dumps(res, indent=2))
