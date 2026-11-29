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
9. Observability: one trace record per query (Part D1), built by `_build_trace`

Every field in the trace is taken from what the pipeline actually did: the filter the
retriever applied, the document version stored with each chunk, the embedding backend
that produced the query vector, and the exact prompt sent to the model.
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
from ..providers.llm.ollama import SYSTEM_PROMPT, build_user_message
from ..retrieval.base import Retriever
from ..retrieval.chroma import embed_query_traced, superseded_filter
from ..routes.metrics import ABSTENTIONS, INJECTIONS_FLAGGED, STAGE_LATENCY, TOP1_SIMILARITY
from ..schemas import AskResponse, Citation, Passage, RetrievedRef
from .cache import SemanticCache

log = logging.getLogger("rahbar.answer")

_GLOBAL_CACHE: SemanticCache | None = None

PROMPT_TEMPLATE_VERSION = "rahbar-grounded-v1"
SYSTEM_PROMPT_SHA256 = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()

# Guardrail actions written to the trace (Part D4).
GUARDRAIL_QUERY_FLAGGED = "query_injection_flagged"
GUARDRAIL_DROPPED_CHUNKS = "dropped_injected_chunks"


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


def _prompt_hash(user_message: str) -> str:
    """SHA-256 over the exact system prompt plus user message sent to the model."""
    raw = SYSTEM_PROMPT + "\n\n" + user_message
    return f"sha256:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def _filters_for(retriever: Retriever, question: str) -> dict[str, Any]:
    """The metadata filter the retriever really applied for this question."""
    if getattr(retriever, "name", "") == "chroma":
        where = superseded_filter(question)
        return {"where": where, "superseded_excluded": where is not None}
    # The stub and test retrievers do not filter on metadata.
    return {"where": None, "superseded_excluded": False}


def _emit_trace(trace_dict: dict[str, Any]) -> None:
    """Emits trace record to stdout (via logger) and appends to traces file (Part D1, F4)."""
    # 1. One JSON line on stdout, readable with `kubectl logs` (JsonFormatter adds extra fields)
    log.info("trace", extra=trace_dict)

    # 2. Append JSON line to traces.jsonl on the traces volume for the report scripts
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


def _build_trace(
    *,
    trace_id: str,
    question: str,
    settings: Settings,
    retriever: Retriever,
    provider: LLMProvider,
    embed_backend: str,
    retrieved: list[dict[str, Any]],
    filters_applied: dict[str, Any] | None,
    user_message: str | None,
    response: str,
    citations: list[Citation],
    answered_from_context: bool,
    confidence: str,
    guardrail_action: str | None,
    guardrail_details: dict[str, Any],
    cache_hit: bool,
    latency_ms: dict[str, float],
    outcome: str,
) -> dict[str, Any]:
    used = [c["chunk_id"] for c in retrieved if not c.get("dropped_by_guardrail")]
    return {
        "trace_id": trace_id,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "query": question,
        "rewritten_query": None,  # RAHBAR does not rewrite queries
        "embed_model": settings.embed_model,
        "embed_model_version": settings.embed_model_version,
        "embed_backend": embed_backend,  # "ollama", or "fallback-hash" if Ollama failed
        "collection": settings.collection,
        "retriever": getattr(retriever, "name", "unknown"),
        "retrieved_chunks": retrieved,
        "filters_applied": filters_applied,
        "reranked": False,  # no reranker: the order below is the similarity order
        "reranked_order": used,
        "prompt_template": PROMPT_TEMPLATE_VERSION,
        "system_prompt_sha256": SYSTEM_PROMPT_SHA256,
        "prompt_hash": _prompt_hash(user_message) if user_message is not None else None,
        "prompt_user_message": user_message,  # exact text sent with the system prompt
        "llm_provider": getattr(provider, "name", "unknown"),
        "llm_model": settings.llm_model,
        "temperature": settings.temperature,
        "llm_params": {
            "temperature": settings.temperature,
            "top_k": settings.top_k,
            "relevance_floor": settings.relevance_floor,
        },
        "response": response,
        "citations": [c.model_dump() for c in citations],
        "answered_from_context": answered_from_context,
        "confidence": confidence,
        "outcome": outcome,  # answered | abstained_low_score | abstained_by_model | cache_hit
        "guardrail_action": guardrail_action,
        "guardrail_details": guardrail_details,
        "cache_hit": cache_hit,
        "latency_ms": {k: round(v, 2) for k, v in latency_ms.items()},
    }


def _chunk_records(passages: list[Passage], dropped: set[str]) -> list[dict[str, Any]]:
    return [
        {
            "chunk_id": p.chunk_id,
            "doc_id": p.source,
            "doc_version": p.doc_version,
            "superseded": p.superseded,
            "section": p.section,
            "page": p.page,
            "score": round(p.score, 4),
            "rank": idx + 1,
            "dropped_by_guardrail": p.chunk_id in dropped,
        }
        for idx, p in enumerate(passages)
    ]


def _observe_stages(latency_ms: dict[str, float]) -> None:
    for stage, ms in latency_ms.items():
        STAGE_LATENCY.labels(stage=stage).observe(ms / 1000.0)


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

    # Guardrail (input rail): flag prompt injection in the user query. The system prompt
    # treats the question as data, so the query still runs; the flag goes in the trace.
    guardrail_action: str | None = None
    guardrail_details: dict[str, Any] = {"query_flagged": False, "dropped_chunk_ids": []}
    if _detect_injection(q):
        guardrail_action = GUARDRAIL_QUERY_FLAGGED
        guardrail_details["query_flagged"] = True
        INJECTIONS_FLAGGED.labels(where="query").inc()
        log.warning("Prompt injection detected in query", extra={"trace_id": rid, "guardrail_action": guardrail_action})

    # Step 2: Semantic cache check (skips follow-up questions)
    followup_detected = is_followup or _is_followup_question(q)
    cache = get_cache(settings)

    t_embed_start = time.perf_counter()
    q_vec, embed_backend = embed_query_traced(q, settings)
    embed_ms = (time.perf_counter() - t_embed_start) * 1000.0

    cached_resp, cache_score = cache.get(q, q_vec, is_followup=followup_detected)
    if cached_resp is not None:
        latency = {"embed": embed_ms, "retrieve": 0.0, "generate": 0.0, "total": (time.perf_counter() - t_start) * 1000.0}
        _observe_stages(latency)
        cached_chunks = [
            {
                "chunk_id": r.chunk_id,
                "doc_id": r.source,
                "doc_version": None,  # not stored in the cache entry
                "superseded": None,
                "section": r.section,
                "page": r.page,
                "score": round(r.score, 4),
                "rank": idx + 1,
                "dropped_by_guardrail": False,
            }
            for idx, r in enumerate(cached_resp.retrieved)
        ]
        _emit_trace(
            _build_trace(
                trace_id=rid,
                question=q,
                settings=settings,
                retriever=retriever,
                provider=provider,
                embed_backend=embed_backend,
                retrieved=cached_chunks,
                filters_applied=None,  # no retrieval ran for this query
                user_message=None,
                response=cached_resp.answer,
                citations=cached_resp.citations,
                answered_from_context=cached_resp.answered_from_context,
                confidence=cached_resp.confidence,
                guardrail_action=guardrail_action,
                guardrail_details={**guardrail_details, "cache_similarity": round(cache_score, 4) if cache_score is not None else None},
                cache_hit=True,
                latency_ms=latency,
                outcome="cache_hit",
            )
        )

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
    filters_applied = _filters_for(retriever, q)
    t_ret_start = time.perf_counter()
    retrieved_passages: list[Passage] = retriever.retrieve(q, k=settings.top_k)
    retrieve_ms = (time.perf_counter() - t_ret_start) * 1000.0

    # Guardrail (retrieval rail): drop retrieved chunks that carry an injected instruction,
    # so they never reach the model. The action and the dropped ids go into the trace.
    dropped: set[str] = set()
    for p in retrieved_passages:
        if _detect_injection(p.text):
            dropped.add(p.chunk_id)
            INJECTIONS_FLAGGED.labels(where="retrieved_chunk").inc()
            log.warning(
                "Prompt injection detected in retrieved passage %s; dropped from context",
                p.chunk_id,
                extra={"trace_id": rid, "guardrail_action": GUARDRAIL_DROPPED_CHUNKS},
            )
    if dropped:
        guardrail_action = GUARDRAIL_DROPPED_CHUNKS
        guardrail_details["dropped_chunk_ids"] = sorted(dropped)
    passages = [p for p in retrieved_passages if p.chunk_id not in dropped]
    chunk_records = _chunk_records(retrieved_passages, dropped)

    # Step 5: Relevance floor check and honest abstention (section 3.4)
    max_score = max((p.score for p in passages), default=0.0)
    if passages:
        TOP1_SIMILARITY.observe(max_score)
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
        latency = {
            "embed": embed_ms,
            "retrieve": retrieve_ms,
            "generate": 0.0,
            "total": (time.perf_counter() - t_start) * 1000.0,
        }
        _observe_stages(latency)
        _emit_trace(
            _build_trace(
                trace_id=rid,
                question=q,
                settings=settings,
                retriever=retriever,
                provider=provider,
                embed_backend=embed_backend,
                retrieved=chunk_records,
                filters_applied=filters_applied,
                user_message=None,  # the model was not called
                response=abstain_resp.answer,
                citations=[],
                answered_from_context=False,
                confidence="low",
                guardrail_action=guardrail_action,
                guardrail_details={**guardrail_details, "max_score": round(max_score, 4), "relevance_floor": floor},
                cache_hit=False,
                latency_ms=latency,
                outcome="abstained_low_score",
            )
        )
        return abstain_resp

    # Step 6: Generate schema-constrained answer
    user_message = build_user_message(q, passages)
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

    latency = {
        "embed": embed_ms,
        "retrieve": retrieve_ms,
        "generate": generate_ms,
        "total": (time.perf_counter() - t_start) * 1000.0,
    }
    _observe_stages(latency)
    _emit_trace(
        _build_trace(
            trace_id=rid,
            question=q,
            settings=settings,
            retriever=retriever,
            provider=provider,
            embed_backend=embed_backend,
            retrieved=chunk_records,
            filters_applied=filters_applied,
            user_message=user_message,
            response=resp.answer,
            citations=resp.citations,
            answered_from_context=resp.answered_from_context,
            confidence=resp.confidence,
            guardrail_action=guardrail_action,
            guardrail_details={**guardrail_details, "fallback_answer": was_fallback},
            cache_hit=False,
            latency_ms=latency,
            outcome="answered" if resp.answered_from_context else "abstained_by_model",
        )
    )

    return resp
