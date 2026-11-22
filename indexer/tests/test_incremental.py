"""Unit tests for A2 Incremental Updates & State Tracking."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pipeline.config import IndexerSettings
from pipeline.models import Chunk, Document, Page
from pipeline.store import delete_document_chunks, store_incremental


def test_delete_document_chunks_prevents_orphan_chunks() -> None:
    mock_collection = MagicMock()
    mock_collection.get.return_value = {"ids": ["chunk-1", "chunk-2"]}

    mock_client = MagicMock()
    mock_client.get_collection.return_value = mock_collection

    settings = IndexerSettings(
        embed_model="nomic-embed-text",
        chroma_host="localhost",
        chroma_port=8000,
        collection="test-col",
        corpus_dir="/tmp",
        chunk_size=400,
        chunk_overlap=50,
        ollama_url="http://localhost:11434",
    )

    from pipeline import store
    orig_get_col = store.get_or_create_collection
    store.get_or_create_collection = lambda c, s: mock_collection

    try:
        deleted_count = delete_document_chunks(mock_client, settings, "deleted_policy.pdf")
        assert deleted_count == 2
        mock_collection.delete.assert_called_once_with(ids=["chunk-1", "chunk-2"])
    finally:
        store.get_or_create_collection = orig_get_col


def test_store_incremental_replaces_and_deletes() -> None:
    mock_collection = MagicMock()
    mock_collection.get.return_value = {"ids": ["old-chunk"]}

    from pipeline import store
    orig_get_client = store.get_client
    orig_get_col = store.get_or_create_collection

    mock_client = MagicMock()
    store.get_client = lambda s: mock_client
    store.get_or_create_collection = lambda c, s: mock_collection

    settings = IndexerSettings(
        embed_model="nomic-embed-text",
        chroma_host="localhost",
        chroma_port=8000,
        collection="test-col",
        corpus_dir="/tmp",
        chunk_size=400,
        chunk_overlap=50,
        ollama_url="http://localhost:11434",
    )

    new_chunk = Chunk(
        id="c-new",
        text="Updated rule text",
        source="updated.md",
        section="1.0",
        page=1,
        doc_version="2026",
        superseded=False,
    )

    try:
        count = store_incremental(
            chunks=[new_chunk],
            vectors=[[0.1] * 768],
            sources_to_replace=["updated.md"],
            sources_to_delete=["obsolete.md"],
            settings=settings,
        )
        assert count == 1
        mock_collection.upsert.assert_called_once()
    finally:
        store.get_client = orig_get_client
        store.get_or_create_collection = orig_get_col
