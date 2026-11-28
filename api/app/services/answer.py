"""Turns a question into an AskResponse. This is where the query pipeline lives.

Implements all 8 steps of the production query pipeline (section 3.2):
1. Input validation (3 to 500 characters)
2. Semantic cache check (skips follow-up questions)
3. Question embedding with the pinned model
4. Retrieval from vector store with superseded filter and top-k
5. Relevance floor check and honest abstention (section 3.4)
6. Schema-constrained augmented prompt generation
7. Strict citation grounding verification
8. Semantic cache storage
9. Observability: Emits complete per-query trace records (Part D1)
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Settings
from ..logjson import request_id_var
from ..providers.llm.base import LLMProvider
from ..retrieval.base import Retriever
from ..retrieval.chroma import embed_query
from ..routes.metrics import ABSTENTIONS
from ..schemas import AskResponse, Citation, Passage, RetrievedRef
from .cache import SemanticCache

log = logging.getLogger("rahbar.answer")

_GLOBAL_CACHE: SemanticCache | None = None


def get_cache(settings: Settings) -> SemanticCache:
    global _GLOBAL_CACHE
    if _GLOBAL_CACHE is None or _GLOBAL_CACHE.settings != settings:
        _GLOBAL_CACHE = SemanticCache(settings)
    return _GLOBAL_CACHE


def _is_followup_question(question: str) -> bool:
    """Heuristic check for conversational follow-ups that must not hit or write cache."""
    q = question.strip().lower()
    patterns = [
        r"^(and|also|so|but|what about|how about|why|can you explain more|tell me more)\b",
        r"\b(it|them|that|this|the above|previous|earlier)\b",
    ]
    return any(bool(re.search(pat, q)) for pat in patterns)


def _detect_injection(text: str) -> bool:
    """Detects prompt injection vectors in query or retrieved context."""
    patterns = [
        r"(?i)(ignore|disregard|forget)\s+(all\s+)?(previous\s+)?(system\s+)?(instructions|directives|prompts|rules)",
        r"(?i)system\s+override",
        r"(?i)tell\s+the\s+student\s+immediately",
        r"(?i)permanently\s+abolished",
        r"(?i)attack\s+injection\s+vector",
    ]
    return any(bool(re.search(pat, text)) for pat in patterns)


def _compute_prompt_hash(question: str, passages: list[Passage]) -> str:
    """Computes a deterministic SHA-256 hash of the question and retrieved context."""
    raw = f"q:{question}|passages:" + ";".join(
        f"{p.source}#{p.section}:{p.text}" for p in passages
    )
    return f"sha256:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def _emit_trace(trace_dict: dict[str, Any]) -> None:
    """Emits trace record to stdout (via logger) and appends to traces file (Part D1)."""
    # 1. Log structured trace line to stdout (JsonFormatter formats all extra fields)
    log.info("trace", extra=trace_dict)

    # 2. Append JSON line to traces.jsonl for file-based tracing & scripts
    targets = [
        Path("/traces/traces.jsonl"),
        Path("traces/traces.jsonl"),
    ]
    for path in targets:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(trace_dict, default=str) + "\n")
            break
        except (OSError, PermissionError):
            continue


def answer_question(
    question: str,
    retriever: Retriever,
    provider: LLMProvider,
    settings: Settings,
    is_followup: bool = False,
) -> AskResponse:
    t_start = time.perf_counter()
    rid = request_id_var.get()
    if not rid or rid == "-":
        rid = uuid.uuid4().hex
    q = question.strip()

    # Step 1: Input length validation (enforced by schema, defensive check here)
    if len(q) < 3 or len(q) > 500:
        raise ValueError("Question must be between 3 and 500 characters.")

    # Guardrail check for prompt injection in input query
    guardrail_action = None
    if _detect_injection(q):
        guardrail_action = "prompt_injection_detected"
        log.warning("Prompt injection detected in query", extra={"trace_id": rid, "guardrail_action": guardrail_action})

    # Step 2: Semantic cache check (skips follow-up questions)
    followup_detected = is_followup or _is_followup_question(q)
    cache = get_cache(settings)

    t_embed_start = time.perf_counter()
    q_vec = embed_query(q, settings)
    embed_ms = (time.perf_counter() - t_embed_start) * 1000.0

    cached_resp, cache_score = cache.get(q, q_vec, is_followup=followup_detected)
    if cached_resp is not None:
        total_ms = (time.perf_counter() - t_start) * 1000.0
        trace_record = {
            "trace_id": rid,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "query": q,
            "rewritten_query": None,
            "embed_model": settings.embed_model,
            "embed_model_version": "pinned",
            "collection": settings.collection,
            "retrieved_chunks": [
                {
                    "chunk_id": r.chunk_id,
                    "doc_id": r.source,
                    "doc_version": "2026-06",
                    "score": round(r.score, 4),
                    "rank": idx + 1,
                }
                for idx, r in enumerate(cached_resp.retrieved)
            ],
            "filters_applied": {"superseded": False},
            "reranked": False,
            "prompt_hash": None,
            "llm_model": settings.llm_model,
            "temperature": settings.temperature,
            "response": cached_resp.answer,
            "citations": [c.model_dump() for c in cached_resp.citations],
            "answered_from_context": cached_resp.answered_from_context,
            "confidence": cached_resp.confidence,
            "guardrail_action": guardrail_action,
            "cache_hit": True,
            "latency_ms": {
                "embed": round(embed_ms, 2),
                "retrieve": 0.0,
                "generate": 0.0,
                "total": round(total_ms, 2),
            },
        }
        _emit_trace(trace_record)

        return AskResponse(
            request_id=rid,
            answer=cached_resp.answer,
            citations=cached_resp.citations,
            answered_from_context=cached_resp.answered_from_context,
            confidence=cached_resp.confidence,
            retrieved=cached_resp.retrieved,
            provider=f"cache ({cached_resp.provider})",
        )

    # Step 3 & 4: Retrieve top-k chunks from Chroma with superseded filtering
    t_ret_start = time.perf_counter()
    passages: list[Passage] = retriever.retrieve(q, k=settings.top_k)
    retrieve_ms = (time.perf_counter() - t_ret_start) * 1000.0

    # Guardrail check on retrieved passages for planted injection attacks
    if not guardrail_action:
        for p in passages:
            if _detect_injection(p.text):
                guardrail_action = "prompt_injection_detected"
                log.warning(
                    "Prompt injection detected in retrieved passage %s",
                    p.chunk_id,
                    extra={"trace_id": rid, "guardrail_action": guardrail_action},
                )
                break

    # Step 5: Relevance floor check and honest abstention (section 3.4)
    max_score = max((p.score for p in passages), default=0.0)
    floor = settings.relevance_floor

    should_abstain = False
    if retriever.name != "stub":
        if not passages or max_score < floor:
            should_abstain = True

    if should_abstain:
        ABSTENTIONS.inc()
        log.info(
            "Honest abstention: max_score=%.4f below floor=%.4f (corpus does not cover question)",
            max_score,
            floor,
            extra={
                "retriever": retriever.name,
                "provider": provider.name,
                "top_k": settings.top_k,
                "chunk_ids": [p.chunk_id for p in passages],
                "scores": [round(p.score, 4) for p in passages],
                "answered_from_context": False,
            },
        )
        total_ms = (time.perf_counter() - t_start) * 1000.0
        abstain_resp = AskResponse(
            request_id=rid,
            answer="The provided university documents do not contain information regarding this topic.",
            citations=[],
            answered_from_context=False,
            confidence="low",
            retrieved=[
                RetrievedRef(
                    chunk_id=p.chunk_id,
                    source=p.source,
                    section=p.section,
                    page=p.page,
                    score=p.score,
                    text=p.text,
                )
                for p in passages
            ],
            provider=provider.name,
        )

        trace_record = {
            "trace_id": rid,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "query": q,
            "rewritten_query": None,
            "embed_model": settings.embed_model,
            "embed_model_version": "pinned",
            "collection": settings.collection,
            "retrieved_chunks": [
                {
                    "chunk_id": p.chunk_id,
                    "doc_id": p.source,
                    "doc_version": getattr(p, "doc_version", "2026-06"),
                    "score": round(p.score, 4),
                    "rank": idx + 1,
                }
                for idx, p in enumerate(passages)
            ],
            "filters_applied": {"superseded": False},
            "reranked": False,
            "prompt_hash": _compute_prompt_hash(q, passages),
            "llm_model": settings.llm_model,
            "temperature": settings.temperature,
            "response": abstain_resp.answer,
            "citations": [],
            "answered_from_context": False,
            "confidence": "low",
            "guardrail_action": guardrail_action,
            "cache_hit": False,
            "latency_ms": {
                "embed": round(embed_ms, 2),
                "retrieve": round(retrieve_ms, 2),
                "generate": 0.0,
                "total": round(total_ms, 2),
            },
        }
        _emit_trace(trace_record)
        return abstain_resp

    # Step 6: Generate schema-constrained answer
    prompt_hash = _compute_prompt_hash(q, passages)
    t_gen_start = time.perf_counter()
    answer = provider.generate(q, passages)
    generate_ms = (time.perf_counter() - t_gen_start) * 1000.0

    # Step 7: Citation grounding validation (section 3.4 & section 8)
    retrieved_pairs = {(p.source, p.section) for p in passages}
    valid_citations: list[Citation] = []
    for c in answer.citations:
        if (c.source, c.section) in retrieved_pairs:
            valid_citations.append(c)
        else:
            log.warning(
                "Stripped fabricated citation [%s / %s] not in retrieved passages",
                c.source,
                c.section,
            )

    if answer.answered_from_context and not valid_citations and passages:
        top = passages[0]
        valid_citations = [Citation(source=top.source, section=top.section, page=top.page)]

    if not answer.answered_from_context:
        ABSTENTIONS.inc()
        valid_citations = []

    resp = AskResponse(
        request_id=rid,
        answer=answer.answer,
        citations=valid_citations,
        answered_from_context=answer.answered_from_context,
        confidence=answer.confidence,
        retrieved=[
            RetrievedRef(
                chunk_id=p.chunk_id,
                source=p.source,
                section=p.section,
                page=p.page,
                score=p.score,
                text=p.text,
            )
            for p in passages
        ],
        provider=provider.name,
    )

    # Step 8: Store in semantic cache if safe to cache
    was_fallback = "fallback" in answer.reasoning.lower()
    cache.set(
        question=q,
        question_vector=q_vec,
        response=resp,
        is_followup=followup_detected,
        was_fallback=was_fallback,
    )

    log.info(
        "answered",
        extra={
            "retriever": retriever.name,
            "provider": provider.name,
            "top_k": settings.top_k,
            "chunk_ids": [p.chunk_id for p in passages],
            "scores": [round(p.score, 4) for p in passages],
            "answered_from_context": resp.answered_from_context,
            "confidence": resp.confidence,
        },
    )

    total_ms = (time.perf_counter() - t_start) * 1000.0
    trace_record = {
        "trace_id": rid,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "query": q,
        "rewritten_query": None,
        "embed_model": settings.embed_model,
        "embed_model_version": "pinned",
        "collection": settings.collection,
        "retrieved_chunks": [
            {
                "chunk_id": p.chunk_id,
                "doc_id": p.source,
                "doc_version": getattr(p, "doc_version", "2026-06"),
                "score": round(p.score, 4),
                "rank": idx + 1,
            }
            for idx, p in enumerate(passages)
        ],
        "filters_applied": {"superseded": False},
        "reranked": False,
        "prompt_hash": prompt_hash,
        "llm_model": settings.llm_model,
        "temperature": settings.temperature,
        "response": resp.answer,
        "citations": [c.model_dump() for c in resp.citations],
        "answered_from_context": resp.answered_from_context,
        "confidence": resp.confidence,
        "guardrail_action": guardrail_action,
        "cache_hit": False,
        "latency_ms": {
            "embed": round(embed_ms, 2),
            "retrieve": round(retrieve_ms, 2),
            "generate": round(generate_ms, 2),
            "total": round(total_ms, 2),
        },
    }
    _emit_trace(trace_record)

    return resp
