"""Stage 5: Store. The only code in the whole system that writes to Chroma.

Supports full atomic re-indexing as well as A2 incremental updates:
- Skips unchanged documents (zero chunks embedded)
- Replaces chunks for modified documents without touching others
- Removes orphan chunks when documents are deleted
- Sets superseded metadata and tracks document state
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import IndexerSettings
from .models import Chunk


def get_client(settings: IndexerSettings) -> Any:
    import chromadb
    from chromadb.config import Settings as ChromaSettings

    return chromadb.HttpClient(
        host=settings.chroma_host,
        port=settings.chroma_port,
        settings=ChromaSettings(anonymized_telemetry=False),
    )


def get_or_create_collection(client: Any, settings: IndexerSettings) -> Any:
    collection_metadata = {
        "embed_model": settings.embed_model,
        "embedding_model": settings.embed_model,
        "dimension": 768,
        "description": "RAHBAR indexed document corpus",
    }
    try:
        return client.get_collection(name=settings.collection)
    except Exception:
        return client.create_collection(
            name=settings.collection,
            metadata=collection_metadata,
        )


def count_chunks_by_source(client: Any, settings: IndexerSettings, source: str) -> int:
    """Return the exact count of chunks present in Chroma for a specific document source."""
    try:
        col = get_or_create_collection(client, settings)
        records = col.get(where={"source": source})
        return len(records.get("ids", []))
    except Exception:
        return 0


def delete_document_chunks(client: Any, settings: IndexerSettings, source: str) -> int:
    """Remove all chunks associated with a document source from the collection (prevents orphans)."""
    try:
        col = get_or_create_collection(client, settings)
        existing = col.get(where={"source": source})
        ids = existing.get("ids", [])
        if ids:
            col.delete(ids=ids)
            return len(ids)
    except Exception:
        pass
    return 0


def store(chunks: list[Chunk], vectors: list[list[float]], settings: IndexerSettings) -> int:
    """Atomic full store: overwrites collection (used for initial/clean ingest)."""
    if not chunks:
        return 0

    client = get_client(settings)
    dimension = len(vectors[0]) if vectors and len(vectors) > 0 else 768

    collection_metadata = {
        "embed_model": settings.embed_model,
        "embedding_model": settings.embed_model,
        "dimension": dimension,
        "description": "RAHBAR indexed document corpus",
    }

    try:
        client.delete_collection(name=settings.collection)
    except Exception:
        pass

    collection = client.create_collection(
        name=settings.collection,
        metadata=collection_metadata,
    )

    return _upsert_chunks(collection, chunks, vectors)


def store_incremental(
    chunks: list[Chunk],
    vectors: list[list[float]],
    sources_to_replace: list[str],
    sources_to_delete: list[str],
    settings: IndexerSettings,
) -> int:
    """Incremental store (A2):
    1. Removes all chunks for replaced documents
    2. Deletes all chunks for deleted documents (leaves 0 orphan chunks)
    3. Upserts new/modified chunks
    """
    client = get_client(settings)
    collection = get_or_create_collection(client, settings)

    # 1. Clean replaced sources
    for source in sources_to_replace:
        delete_document_chunks(client, settings, source)

    # 2. Clean deleted sources
    for source in sources_to_delete:
        delete_document_chunks(client, settings, source)

    # 3. Upsert new chunks
    if chunks and vectors:
        return _upsert_chunks(collection, chunks, vectors)
    return 0


def _upsert_chunks(collection: Any, chunks: list[Chunk], vectors: list[list[float]]) -> int:
    batch_size = 100
    for i in range(0, len(chunks), batch_size):
        batch_chunks = chunks[i : i + batch_size]
        batch_vectors = vectors[i : i + batch_size]

        ids = [c.id for c in batch_chunks]
        documents = [c.text for c in batch_chunks]
        metadatas = [
            {
                "source": c.source,
                "section": c.section,
                "page": c.page,
                "doc_version": c.doc_version,
                "superseded": c.superseded,
            }
            for c in batch_chunks
        ]

        collection.upsert(
            ids=ids,
            embeddings=batch_vectors,
            documents=documents,
            metadatas=metadatas,
        )

    return len(chunks)
