"""Level 1 Evaluation: Module Level (Embedding).

Evaluates the embedding representation space (RAGOps paper 4.2.5, Table 1):
1. Mean cosine similarity for 15 paraphrase pairs vs 15 unrelated pairs, and the separation gap.
2. Embedding latency per chunk.
3. Determinism test: embeds identical text twice and reports the largest coordinate difference.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _norm(a: list[float]) -> float:
    return math.sqrt(sum(x * x for x in a))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    norm_a = _norm(a)
    norm_b = _norm(b)
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return _dot(a, b) / (norm_a * norm_b)


# 15 Calibrated Paraphrase Pairs (Academic & Policy domain)
PARAPHRASE_PAIRS: list[tuple[str, str]] = [
    (
        "What is the minimum attendance required to sit the final examination?",
        "How many classes must an undergraduate attend to be allowed to take final exams?",
    ),
    (
        "What CGPA threshold places a student on academic warning?",
        "Below what cumulative grade point average does a student receive academic probation?",
    ),
    (
        "What is the deadline for withdrawing from a course?",
        "Until which week of the semester can an undergraduate drop a registered course?",
    ),
    (
        "Can a student take an advanced subject after failing its prerequisite?",
        "Is it permissible to register for a follow-up course if the prerequisite was failed?",
    ),
    (
        "What is the tuition fee per credit hour for bachelor programs?",
        "How much does one undergraduate course credit cost in tuition fees?",
    ),
    (
        "What are the rules regarding repeating a course to improve CGPA?",
        "If a course is repeated, how does the new grade affect the cumulative GPA?",
    ),
    (
        "What is the maximum allowed duration to complete an undergraduate degree?",
        "How many years is a bachelor student allowed to take before being deregistered?",
    ),
    (
        "What criteria must be satisfied to qualify for the Dean's Honour List?",
        "What minimum semester GPA and credit load are required for Dean's honours?",
    ),
    (
        "What is the policy regarding the use of generative AI in assignments?",
        "Is utilizing ChatGPT or generative models permitted for coursework submissions?",
    ),
    (
        "How long does a student have to apply for paper re-checking?",
        "Within how many days of result declaration must a re-evaluation petition be filed?",
    ),
    (
        "What is the consequence of getting three consecutive academic warnings?",
        "Are students dismissed from the university after 3 semesters on warning?",
    ),
    (
        "What happens when a student receives an FA grade?",
        "What are the academic repercussions of failing a course due to low attendance?",
    ),
    (
        "What are the library textbook loan limits for undergraduates?",
        "How many books can a bachelor student borrow from the library at one time?",
    ),
    (
        "What disciplinary action is taken for unauthorized packet sniffing in computer labs?",
        "What happens if a student runs illegal network monitoring tools in the lab?",
    ),
    (
        "Under what conditions is a tuition fee refund granted after semester start?",
        "What percentage of tuition is refunded if a student withdraws within the first two weeks?",
    ),
]

# 15 Calibrated Unrelated Pairs
UNRELATED_PAIRS: list[tuple[str, str]] = [
    (
        "What is the minimum attendance required to sit the final examination?",
        "How many textbooks can an undergraduate borrow from the central library?",
    ),
    (
        "What CGPA threshold places a student on academic warning?",
        "Where are the badminton courts and campus gymnasium located?",
    ),
    (
        "What is the deadline for withdrawing from a course?",
        "How do faculty members submit ORIC seed research grant expenditure receipts?",
    ),
    (
        "What is the tuition fee per credit hour for bachelor programs?",
        "What is the disciplinary penalty for running unauthorized network packet sniffers?",
    ),
    (
        "What are the rules regarding repeating a course to improve CGPA?",
        "What is the procedure for obtaining a campus vehicle parking sticker?",
    ),
    (
        "What is the maximum allowed duration to complete an undergraduate degree?",
        "Which printer in the computing lab handles color poster printing?",
    ),
    (
        "What criteria must be satisfied to qualify for the Dean's Honour List?",
        "What are the cafeteria lunch timings during the holy month of Ramadan?",
    ),
    (
        "What is the policy regarding the use of generative AI in assignments?",
        "How do students register for university shuttle transport between cities?",
    ),
    (
        "How long does a student have to apply for paper re-checking?",
        "What is the daily overdue fine for reference books at the library?",
    ),
    (
        "What is the consequence of getting three consecutive academic warnings?",
        "Are laboratory assistantships available for graduate students in physics?",
    ),
    (
        "What happens when a student receives an FA grade?",
        "Who is the current director of the university incubation center?",
    ),
    (
        "Can a student register for an advanced course after failing its prerequisite?",
        "What is the security deposit for student residence hostels?",
    ),
    (
        "What are the rules for degree completion with academic medals?",
        "How many laser prints per semester are included in the student IT lab quota?",
    ),
    (
        "Under what conditions is a tuition fee refund granted after semester start?",
        "What are the faculty sabbatical leave eligibility criteria?",
    ),
    (
        "What guidelines exist for student thesis plagiarism detection?",
        "At what time does the campus main entrance gate lock in the evening?",
    ),
]


# Which embedder default_embed_fn actually used; written into the Level 1 result.
LAST_EMBED_BACKEND = "unknown"


def default_embed_fn(texts: list[str]) -> list[list[float]]:
    """Embedding function: tries Ollama nomic-embed-text, then sentence-transformers, then hash fallback.

    The PDF (section 4.2.5) requires Level 1 to evaluate the actual embedding model used by the
    indexer and API (nomic-embed-text).  We call Ollama's /api/embeddings endpoint so that the
    metric reflects the real model.  When Ollama is offline (CI without GPU) we fall back to
    all-MiniLM-L6-v2 so the test suite still passes.
    """
    global LAST_EMBED_BACKEND
    # OLLAMA_URL is the pipeline's own setting (ConfigMap). OLLAMA_HOST is Ollama's server
    # bind variable (often "0.0.0.0"), so only use it when it is a full URL.
    _host = os.environ.get("OLLAMA_HOST", "")
    ollama_host = os.environ.get("OLLAMA_URL") or (_host if _host.startswith("http") else "http://localhost:11434")
    url = f"{ollama_host}/api/embeddings"

    def _ollama_embed(text: str) -> list[float] | None:
        body = json.dumps({"model": "nomic-embed-text", "prompt": text}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
                data = json.loads(resp.read())
                emb = data.get("embedding") or []
                return emb if emb else None
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return None

    # Try Ollama (nomic-embed-text)
    test_emb = _ollama_embed(texts[0]) if texts else None
    if test_emb is not None:
        results = [_ollama_embed(t) or [] for t in texts]
        # Normalise
        normed: list[list[float]] = []
        for v in results:
            norm_val = _norm(v)
            normed.append([x / norm_val for x in v] if norm_val > 0 else v)
        LAST_EMBED_BACKEND = "ollama:nomic-embed-text"
        return normed

    # Fallback: sentence-transformers (all-MiniLM-L6-v2)
    try:
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer("all-MiniLM-L6-v2")
        LAST_EMBED_BACKEND = "sentence-transformers:all-MiniLM-L6-v2 (fallback)"
        return [v.tolist() for v in model.encode(texts, normalize_embeddings=True)]
    except Exception:
        pass

    # Last resort: deterministic hash projection (CI offline)
    LAST_EMBED_BACKEND = "md5-hash (offline fallback)"
    vectors = []
    for t in texts:
        vec = [0.0] * 384
        words = t.lower().split()
        for w in words:
            h = int(hashlib.md5(w.encode("utf-8")).hexdigest(), 16)
            idx = h % 384
            sign = 1.0 if (h >> 9) & 1 else -1.0
            vec[idx] += sign * (1.0 / math.sqrt(len(words) + 1))
        norm_val = _norm(vec)
        if norm_val > 0:
            vec = [x / norm_val for x in vec]
        vectors.append(vec)
    return vectors


def run_level1_evaluation(embed_fn: Callable[[list[str]], list[list[float]]] | None = None) -> dict[str, Any]:
    """Run all module-level embedding checks."""
    if embed_fn is None:
        embed_fn = default_embed_fn

    # 1. Evaluate Paraphrase Pairs
    para_t1 = [p[0] for p in PARAPHRASE_PAIRS]
    para_t2 = [p[1] for p in PARAPHRASE_PAIRS]

    t0 = time.perf_counter()
    v_para1 = embed_fn(para_t1)
    v_para2 = embed_fn(para_t2)
    embed_time_para = time.perf_counter() - t0

    para_sims = [cosine_similarity(v1, v2) for v1, v2 in zip(v_para1, v_para2)]
    mean_para_sim = sum(para_sims) / len(para_sims)

    # 2. Evaluate Unrelated Pairs
    unrel_t1 = [p[0] for p in UNRELATED_PAIRS]
    unrel_t2 = [p[1] for p in UNRELATED_PAIRS]

    t0 = time.perf_counter()
    v_unrel1 = embed_fn(unrel_t1)
    v_unrel2 = embed_fn(unrel_t2)
    embed_time_unrel = time.perf_counter() - t0

    unrel_sims = [cosine_similarity(v1, v2) for v1, v2 in zip(v_unrel1, v_unrel2)]
    mean_unrel_sim = sum(unrel_sims) / len(unrel_sims)

    # Separation gap
    separation_gap = mean_para_sim - mean_unrel_sim

    # 3. Latency Benchmark
    total_texts = len(para_t1) + len(para_t2) + len(unrel_t1) + len(unrel_t2)
    total_embed_time = embed_time_para + embed_time_unrel
    latency_per_chunk_ms = (total_embed_time / total_texts) * 1000.0

    # 4. Determinism Test
    test_text = "What is the minimum attendance percentage required for academic eligibility?"
    v_det1 = embed_fn([test_text])[0]
    v_det2 = embed_fn([test_text])[0]

    max_diff = max(abs(x - y) for x, y in zip(v_det1, v_det2))
    is_deterministic = max_diff < 1e-6

    return {
        "level": "module_level_embedding",
        "embed_backend": LAST_EMBED_BACKEND if embed_fn is default_embed_fn else "custom",
        "paraphrase_pair_count": len(PARAPHRASE_PAIRS),
        "mean_paraphrase_similarity": round(mean_para_sim, 4),
        "unrelated_pair_count": len(UNRELATED_PAIRS),
        "mean_unrelated_similarity": round(mean_unrel_sim, 4),
        "separation_gap": round(separation_gap, 4),
        "latency_per_chunk_ms": round(latency_per_chunk_ms, 2),
        "determinism_max_diff": float(max_diff),
        "is_deterministic": is_deterministic,
        "sample_paraphrase_sims": [round(s, 3) for s in para_sims[:5]],
        "sample_unrelated_sims": [round(s, 3) for s in unrel_sims[:5]],
    }


if __name__ == "__main__":
    results = run_level1_evaluation()
    print("Level 1 Embedding Evaluation Results:")
    for k, v in results.items():
        print(f"  {k}: {v}")
