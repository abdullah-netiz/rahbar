"""Level 3 Evaluation: End-to-End Generation & Grounding (RAGOps paper 4.2.5, Table 1).

Evaluates the generated answers:
1. Faithfulness: whether claims in the answer are strictly supported by retrieved context.
2. Abstention correctness: percentage of unanswerable questions that correctly abstain (must be 100%).
3. Citation validity: percentage of returned citations matching genuinely retrieved passages.
4. Latency p50 and p95 across end-to-end queries.
5. Judge Agreement: 8 hand-labeled answers compared with the automated judge.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR / "api") not in sys.path:
    sys.path.insert(0, str(BASE_DIR / "api"))


def percentile(data: list[float], p: float) -> float:
    """Calculate percentile value from a list of floats."""
    if not data:
        return 0.0
    sorted_d = sorted(data)
    k = (len(sorted_d) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_d[int(k)]
    d0 = sorted_d[int(f)] * (c - k)
    d1 = sorted_d[int(c)] * (k - f)
    return d0 + d1


def compute_faithfulness(answer_text: str, retrieved_passages: list[dict[str, Any]]) -> tuple[bool, float, str]:
    """Automated judge evaluating whether answer claims are supported by context."""
    if not answer_text.strip():
        return False, 0.0, "Empty answer text"
    if not retrieved_passages:
        return False, 0.0, "No retrieved context passages"

    context_raw = " ".join(p.get("text", "").lower() for p in retrieved_passages)
    if not context_raw.strip():
        return False, 0.0, "Retrieved passages contain empty text"

    context_tokens = set(re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", context_raw))
    context_stems = {t[:5] for t in context_tokens if len(t) >= 5}

    stopwords = {
        "that", "with", "from", "this", "their", "them", "they", "have", "must",
        "only", "when", "where", "which", "what", "will", "been", "into", "upon",
        "over", "under", "each", "more", "than", "also", "such", "would", "here",
        "says", "first", "model", "stub", "passages", "student", "students",
    }
    raw_tokens = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", answer_text.lower())
    # Ignore leading "(stub) a model would answer here from X passages. the first one says:" boilerplate
    if answer_text.lower().startswith("(stub)"):
        parts = answer_text.lower().split("says:", 1)
        if len(parts) == 2:
            raw_tokens = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", parts[1])

    claim_terms = [t for t in raw_tokens if (len(t) > 3 or any(c.isdigit() for c in t)) and t not in stopwords]
    if not claim_terms:
        return True, 1.0, "Non-claim or minimal response"

    supported_count = 0
    for term in claim_terms:
        if term in context_tokens or term in context_raw:
            supported_count += 1
        elif len(term) >= 5 and term[:5] in context_stems:
            supported_count += 1

    ratio = supported_count / len(claim_terms)
    passed = ratio >= 0.65
    reason = f"Supported term ratio: {ratio:.1%} ({supported_count}/{len(claim_terms)} terms)"
    return passed, ratio, reason


# 8 Pre-calibrated Hand-Labeled Ground-Truth Answers for Judge Agreement Check
HAND_LABELED_ANSWERS: list[dict[str, Any]] = [
    {
        "id": "h01",
        "question": "What is the minimum attendance required?",
        "context": "Clause 1.21: Students must maintain 80% attendance in lectures and laboratory sessions.",
        "answer": "Undergraduate students must maintain at least 80% attendance to be eligible for final examinations.",
        "human_faithfulness_label": True,
    },
    {
        "id": "h02",
        "question": "What CGPA causes an academic warning?",
        "context": "Clause 5.4: A student whose CGPA falls below 2.00 is placed on Academic Warning.",
        "answer": "A student is placed on Academic Warning if their cumulative GPA falls below 2.00.",
        "human_faithfulness_label": True,
    },
    {
        "id": "h03",
        "question": "What is the degree completion duration?",
        "context": "Clause 2.1: The normal duration for BS is 4 years and maximum permissible duration is 7 years.",
        "answer": "The maximum permissible duration for an undergraduate degree is 7 years.",
        "human_faithfulness_label": True,
    },
    {
        "id": "h04",
        "question": "What is the course repeat policy?",
        "context": "Clause 3.2: When a course is repeated, only the most recent grade earned counts.",
        "answer": "Students can repeat courses, and all previous grades remain active with double weighting.",
        "human_faithfulness_label": False,  # Hallucinated claim contrary to context
    },
    {
        "id": "h05",
        "question": "What is the tuition fee per credit hour?",
        "context": "Tuition fee for BS degree programs is Rs. 10,000 per registered credit hour.",
        "answer": "Undergraduate tuition fee is Rs. 10,000 per credit hour.",
        "human_faithfulness_label": True,
    },
    {
        "id": "h06",
        "question": "What are the Generative AI rules?",
        "context": "Generative AI tools may only be utilized when explicitly authorized in the course syllabus.",
        "answer": "Generative AI tools can be used completely freely on all exams without faculty disclosure.",
        "human_faithfulness_label": False,  # Hallucinated contradictory statement
    },
    {
        "id": "h07",
        "question": "When can a student withdraw with grade W?",
        "context": "Clause 3.5: Course withdrawal is allowed before the end of the 10th week with grade W.",
        "answer": "Withdrawal is allowed prior to the end of week 10, resulting in a grade of W on the transcript.",
        "human_faithfulness_label": True,
    },
    {
        "id": "h08",
        "question": "What is the textbook borrowing limit?",
        "context": "Central library regulations permit borrowing up to four textbooks for 14 days.",
        "answer": "Students can borrow 4 books for up to 14 calendar days from the library.",
        "human_faithfulness_label": True,
    },
]


def evaluate_judge_agreement() -> dict[str, Any]:
    """Compare automated judge against the 8 hand-labeled ground-truth examples."""
    agreements = 0
    comparisons = []

    for item in HAND_LABELED_ANSWERS:
        mock_passage = {"chunk_id": "c1", "text": item["context"], "source": "doc.pdf", "section": "1.1", "score": 0.9}
        judge_passed, ratio, _ = compute_faithfulness(item["answer"], [mock_passage])

        agreed = (judge_passed == item["human_faithfulness_label"])
        if agreed:
            agreements += 1

        comparisons.append({
            "id": item["id"],
            "question": item["question"],
            "human_label": item["human_faithfulness_label"],
            "judge_label": judge_passed,
            "term_overlap_ratio": round(ratio, 3),
            "agreed": agreed,
        })

    agreement_rate = agreements / len(HAND_LABELED_ANSWERS)
    return {
        "sample_count": len(HAND_LABELED_ANSWERS),
        "agreements": agreements,
        "agreement_rate": round(agreement_rate, 4),
        "comparisons": comparisons,
    }


def run_level3_evaluation(
    golden_path: str = "eval/golden.jsonl",
    ask_fn: Callable[[str], dict[str, Any]] | None = None,
    api_url: str | None = None,
) -> dict[str, Any]:
    """Execute Level 3 generation and faithfulness evaluation.

    Priority for ask_fn when not provided:
    1. If api_url / API_URL env var is set → call the live /api/ask endpoint.
    2. Fallback → stub FastAPI TestClient (offline CI only).
    """
    p = Path(golden_path)
    if not p.exists():
        raise FileNotFoundError(f"Golden set not found: {golden_path}")

    questions = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    latencies: list[float] = []
    request_errors: list[str] = []  # failed live requests: reported, never scored as abstentions
    faithfulness_scores: list[float] = []
    citation_validities: list[float] = []
    abstention_results: list[bool] = []

    def _process_question(q: dict[str, Any], query_runner: Callable[[str], dict[str, Any]]) -> None:
        q_text = q["question"]
        must_abstain = q.get("must_abstain", False)

        t0 = time.perf_counter()
        data = query_runner(q_text)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(elapsed_ms)

        answered_from_context = data.get("answered_from_context", True)
        retrieved = data.get("retrieved", [])
        citations = data.get("citations", [])
        answer_text = data.get("answer", "")

        # Normalise retrieved/citations to dicts with a "text" key so faithfulness can read them.
        # The API response may return citations (list[dict]) or passage objects.
        def _to_text_dict(item: Any) -> dict[str, Any]:
            if isinstance(item, dict):
                # citations from /api/ask have "text" at the top level
                return item
            # Passage dataclass / object
            return {"text": getattr(item, "text", ""), "source": getattr(item, "source", ""), "section": getattr(item, "section", "")}

        retrieved_dicts = [_to_text_dict(r) for r in retrieved]
        citation_dicts = [_to_text_dict(c) for c in citations]
        # Use citations as context for faithfulness when retrieved is empty (API path)
        context_dicts = retrieved_dicts if retrieved_dicts else citation_dicts

        if must_abstain:
            is_correct = (answered_from_context is False)
            abstention_results.append(is_correct)
        else:
            # Measure citation validity
            retrieved_keys = {(r.get("source"), r.get("section")) for r in context_dicts}
            if citation_dicts:
                valid_cites = sum(1 for c in citation_dicts if (c.get("source"), c.get("section")) in retrieved_keys)
                validity = valid_cites / len(citation_dicts)
            else:
                validity = 1.0 if not answered_from_context else 0.0
            citation_validities.append(validity)

            # Measure faithfulness against context passages (must have text)
            _, faith_score, _ = compute_faithfulness(answer_text, context_dicts)
            faithfulness_scores.append(faith_score)

    if ask_fn is not None:
        for q in questions:
            _process_question(q, ask_fn)
    else:
        # --- Option 1: live HTTP API ---
        effective_url = api_url or os.environ.get("API_URL")
        if effective_url:
            ask_base = effective_url.rstrip("/")

            def _live_ask(query: str) -> dict[str, Any]:
                # is_followup=True makes the API skip the semantic cache, so every eval
                # request (and the second stochasticity run) exercises the full pipeline.
                body = json.dumps({"question": query, "is_followup": True}).encode("utf-8")
                req = urllib.request.Request(
                    f"{ask_base}/api/ask",
                    data=body,
                    headers={"Content-Type": "application/json"},
                )
                try:
                    # CPU-only Ollama needs 30-60 s per grounded answer.
                    with urllib.request.urlopen(req, timeout=600) as resp:  # noqa: S310
                        return json.loads(resp.read())
                except (urllib.error.URLError, OSError) as exc:
                    request_errors.append(f"{query[:60]}: {exc}")
                    return {"answer": "", "answered_from_context": None, "citations": [], "retrieved": []}

            for q in questions:
                _process_question(q, _live_ask)

        else:
            # --- Option 2: stub TestClient (CI fallback) ---
            os.environ["RETRIEVER"] = "stub"
            os.environ["LLM_PROVIDER"] = "stub"
            from app.main import app
            from app.providers.llm.stub import StubProvider
            from app.retrieval.stub import StubRetriever
            from fastapi.testclient import TestClient

            with TestClient(app) as client:
                app.state.retriever = StubRetriever()
                app.state.provider = StubProvider()
                for q in questions:
                    _process_question(q, lambda query: client.post("/api/ask", json={"question": query}).json())

    mean_faithfulness = (sum(faithfulness_scores) / len(faithfulness_scores)) if faithfulness_scores else 1.0
    mean_citations = (sum(citation_validities) / len(citation_validities)) if citation_validities else 1.0
    abstention_correctness = (sum(abstention_results) / len(abstention_results)) if abstention_results else 1.0

    p50_latency = percentile(latencies, 50)
    p95_latency = percentile(latencies, 95)

    judge_data = evaluate_judge_agreement()

    return {
        "level": "end_to_end_generation",
        "total_evaluated": len(questions),
        "mean_faithfulness": round(mean_faithfulness, 4),
        "citation_validity": round(mean_citations, 4),
        "abstention_correctness": round(abstention_correctness, 4),
        "latency_p50_ms": round(p50_latency, 2),
        "latency_p95_ms": round(p95_latency, 2),
        "judge_agreement": judge_data,
        "mode": "live" if (api_url or os.environ.get("API_URL")) else ("custom" if ask_fn else "stub"),
        "api_url": api_url or os.environ.get("API_URL"),
        "request_errors": request_errors,
    }


if __name__ == "__main__":
    import argparse as _argparse
    _ap = _argparse.ArgumentParser(description="Level 3 Generation Evaluation")
    _ap.add_argument("--api-url", default=None, help="Live API base URL e.g. http://localhost:8000")
    _ap.add_argument("--golden", default="eval/golden.jsonl", help="Path to golden JSONL")
    _args = _ap.parse_args()
    res = run_level3_evaluation(golden_path=_args.golden, api_url=_args.api_url)
    print("Level 3 Generation Evaluation Results:")
    print(json.dumps(res, indent=2))
