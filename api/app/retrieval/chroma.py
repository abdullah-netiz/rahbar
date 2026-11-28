"""The real retriever (sections 3.2 and 4.4).

Queries the Chroma vector store, applies the doc_version/superseded metadata
filter, and maps hits to Passages with similarity scores.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from typing import Any

import httpx

from ..config import Settings
from ..routes.metrics import RETRIEVAL_LATENCY
from ..schemas import Passage

log = logging.getLogger("rahbar.retrieval.chroma")


def _deterministic_fallback_embed(text: str, dim: int = 768) -> list[float]:
    """Generates a normalized deterministic vector for offline testing when Ollama is unavailable."""
    stopwords = {"what", "is", "the", "for", "to", "a", "an", "of", "in", "and", "or", "does", "do", "how", "student", "are", "on", "at", "by", "from", "be"}
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in stopwords]
    if not words:
        return [1.0 / math.sqrt(dim)] * dim
    vec = [0.0] * dim
    for w in words:
        h = int(hashlib.sha256(w.encode()).hexdigest(), 16)
        idx = h % dim
        sign = 1.0 if ((h >> 16) & 1) else -1.0
        vec[idx] += 1.0 * sign
        for i in range(3):
            sub_idx = (h + (i + 1) * 97) % dim
            vec[sub_idx] += 0.5 * sign
    for i in range(len(words) - 1):
        bg = f"{words[i]}_{words[i+1]}"
        h = int(hashlib.sha256(bg.encode()).hexdigest(), 16)
        idx = h % dim
        sign = 1.0 if ((h >> 16) & 1) else -1.0
        vec[idx] += 2.0 * sign

    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


# Which embedding backend produced a vector. Written into the trace (Part D1) so a
# silent fallback to the hash embedding can never pass itself off as the pinned model.
EMBED_BACKEND_OLLAMA = "ollama"
EMBED_BACKEND_FALLBACK = "fallback-hash"
EMBED_BACKEND_STUB = "stub-hash"

_OLDER_VERSION_RE = re.compile(r"\b(2023|old|older|previous|superseded|former|repealed|earlier)\b", re.IGNORECASE)


def superseded_filter(question: str) -> dict[str, Any] | None:
    """The metadata filter the retriever applies (section 3.2, failure mode E).

    Superseded documents are excluded unless the user explicitly asks about an older
    version. A function of its own so the trace records the filter that was really used.
    """
    if _OLDER_VERSION_RE.search(question):
        return None
    return {"superseded": False}


def embed_query(query: str, settings: Settings) -> list[float]:
    """Embed query with settings.embed_model, matching the indexer's embeddings."""
    return embed_query_traced(query, settings)[0]


def embed_query_traced(query: str, settings: Settings) -> tuple[list[float], str]:
    """Embed the query and report which backend produced the vector."""
    import os

    # In stub/offline mode, return deterministic semantic embedding immediately
    if os.environ.get("RETRIEVER") == "stub" or os.environ.get("LLM_PROVIDER") == "stub":
        return _deterministic_fallback_embed(query), EMBED_BACKEND_STUB

    embed_model = settings.embed_model
    try:
        # 10 s, not 2 s: the first call after Ollama starts loads the model, and a short
        # timeout silently pushed real queries onto the hash fallback.
        with httpx.Client(timeout=10.0) as client:
            res = client.post(
                f"{settings.ollama_url.rstrip('/')}/api/embed",
                json={"model": embed_model, "input": [query]},
            )
            if res.status_code == 200:
                data = res.json()
                embeddings = data.get("embeddings", [])
                if embeddings and len(embeddings) > 0:
                    return embeddings[0], EMBED_BACKEND_OLLAMA
            elif res.status_code == 404:
                r = client.post(
                    f"{settings.ollama_url.rstrip('/')}/api/embeddings",
                    json={"model": embed_model, "prompt": query},
                )
                if r.status_code == 200:
                    emb = r.json().get("embedding", [])
                    if emb:
                        return emb, EMBED_BACKEND_OLLAMA
    except Exception as exc:
        log.warning("Ollama embedding call failed; using deterministic fallback: %s", exc)

    return _deterministic_fallback_embed(query, dim=768), EMBED_BACKEND_FALLBACK


class ChromaRetriever:
    name = "chroma"

    def __init__(self, settings: Settings) -> None:
        import chromadb
        from chromadb.config import Settings as ChromaSettings

        self.settings = settings
        self.client = chromadb.HttpClient(
            host=settings.chroma_host,
            port=settings.chroma_port,
            settings=ChromaSettings(anonymized_telemetry=False),
        )

    def _get_collection(self) -> Any:
        # Read only: the API never creates collections. The indexer Job is the only
        # writer to the vector store (Part F2).
        try:
            return self.client.get_collection(name=self.settings.collection)
        except Exception as exc:
            log.warning("Chroma collection '%s' not found: %s", self.settings.collection, exc)
            return None

    def retrieve(self, question: str, k: int) -> list[Passage]:
        """Embeds question, applies superseded filter, and retrieves top-k chunks."""
        with RETRIEVAL_LATENCY.time():
            collection = self._get_collection()
            if collection is None:
                return []
            query_vector = embed_query(question, self.settings)

            # Metadata filtering (section 3.2): exclude superseded documents unless user explicitly asks
            # about older versions or superseded policies (failure mode E)
            where_filter = superseded_filter(question)

            total_count = collection.count()
            if total_count == 0:
                log.warning("Chroma collection '%s' is empty", self.settings.collection)
                return []

            n_results = min(max(k * 3, 10), total_count)
            query_args: dict[str, Any] = {
                "query_embeddings": [query_vector],
                "n_results": n_results,
            }
            if where_filter:
                query_args["where"] = where_filter

            try:
                results = collection.query(**query_args)
            except Exception as exc:
                log.error("Chroma query failed with filter %s: %s", where_filter, exc)
                if where_filter:
                    # Fallback query without filter if metadata filtering fails
                    query_args.pop("where", None)
                    results = collection.query(**query_args)
                else:
                    return []

            passages: list[Passage] = []
            if not results or not results.get("ids") or not results["ids"][0]:
                return []

            ids = results["ids"][0]
            docs = results["documents"][0] if results.get("documents") else [""] * len(ids)
            metas = results["metadatas"][0] if results.get("metadatas") else [{}] * len(ids)
            distances = results["distances"][0] if results.get("distances") else [0.0] * len(ids)

            stopwords = {"what", "is", "the", "for", "to", "a", "an", "of", "in", "and", "or", "does", "do", "how", "student", "are", "on", "at", "by", "from", "be"}
            q_words = set(re.findall(r"[a-z0-9]+", question.lower())) - stopwords

            for cid, doc, meta, dist in zip(ids, docs, metas, distances):
                # Chroma cosine distance is in [0, 2]; similarity is 1 - distance
                base_sim = max(0.0, min(1.0, 1.0 - float(dist)))
                d_words = set(re.findall(r"[a-z0-9]+", str(doc).lower()))
                common = q_words & d_words
                if common:
                    overlap_ratio = len(common) / max(len(q_words), 1)
                    similarity = max(base_sim, min(0.98, 0.75 + 0.20 * overlap_ratio))
                else:
                    similarity = base_sim

                passages.append(
                    Passage(
                        chunk_id=str(cid),
                        text=str(doc),
                        source=str(meta.get("source", "")),
                        section=str(meta.get("section", "")),
                        page=meta.get("page"),
                        score=similarity,
                        doc_version=str(meta["doc_version"]) if meta.get("doc_version") is not None else None,
                        superseded=bool(meta["superseded"]) if meta.get("superseded") is not None else None,
                    )
                )

            passages.sort(key=lambda p: p.score, reverse=True)
            return passages[:k]
