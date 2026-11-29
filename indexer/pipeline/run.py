"""The indexer Job's entry point. It runs once and exits (section 4.2).

Enhanced for Assignment 03 (RAGOps Parts A1 & A2):
- A1: Verification stage runs before chunking; quarantines defective files
- A2: Incremental update embeds 0 chunks on unchanged corpus, cleans deleted orphans,
      replaces modified documents, and archives superseded versions with rollback support.

Usage:
    python -m pipeline.run --dummy          # offline dummy chunks
    python -m pipeline.run --incremental    # incremental update (A2)
    python -m pipeline.run --force-reindex  # clean full index rebuild
    python -m pipeline.run --rollback <src> # restore superseded document
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .config import IndexerSettings, get_settings
from .models import Chunk, Document
from .verify import DocumentVerifier


def log(msg: str, **fields: object) -> None:
    print(
        json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "logger": "rahbar.indexer",
                "msg": msg,
                **fields,
            }
        ),
        flush=True,
    )


def _front_matter(path: Path) -> dict[str, str]:
    """Read `key: value` lines between leading '---' markers."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return {}
    if not lines or lines[0].strip() != "---":
        return {}
    meta: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    return meta


def _extract_title(path: Path, meta: dict[str, str]) -> str | None:
    if "title" in meta and meta["title"].strip():
        return meta["title"].strip()
    if path.suffix.lower() == ".md":
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("# "):
                    return line[2:].strip()
        except Exception:
            pass
        return None
    return path.stem.replace("-", " ").replace("_", " ").title()


def discover(corpus_dir: str) -> list[tuple[Path, str, bool]]:
    """List (path, doc_version, superseded) for every document in corpus."""
    root = Path(corpus_dir)
    index = root / "_index.json"
    if index.exists():
        entries = json.loads(index.read_text(encoding="utf-8"))
        return [
            (
                root / e["file"],
                str(e.get("doc_version", "unknown")),
                bool(e.get("superseded", False)),
            )
            for e in entries
            if (root / e["file"]).exists()
        ]
    found = []
    for path in sorted(root.glob("*")):
        if path.is_dir():
            continue
        if path.suffix.lower() not in {".pdf", ".md", ".html", ".txt"}:
            continue
        name_lower = path.name.lower()
        if name_lower.startswith("readme") or name_lower.startswith("manifest") or name_lower.startswith("."):
            continue
        meta = _front_matter(path) if path.suffix.lower() == ".md" else {}
        doc_version = meta.get("doc_version") or meta.get("date")
        if not doc_version and path.suffix.lower() != ".md":
            doc_version = "2026-06"
        superseded = meta.get("superseded", "false").lower() == "true"
        found.append((path, str(doc_version or "unknown"), superseded))
    return found


def _load_index_state(state_path: Path) -> dict[str, dict[str, Any]]:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_index_state(state_path: Path, state: dict[str, dict[str, Any]]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def run_pipeline(settings: IndexerSettings, force_reindex: bool = False, verify_enabled: bool = True) -> int:
    from .chunk import chunk
    from .clean import clean
    from .embed import embed
    from .extract import extract
    from .store import count_chunks_by_source, get_client, store, store_incremental
    from .verify import _normalize_doc_family

    corpus_path = Path(settings.corpus_dir)
    state_file = corpus_path / ".index_state.json"
    archive_dir = corpus_path / "archive"
    quarantine_dir = corpus_path / "quarantine"
    archive_dir.mkdir(parents=True, exist_ok=True)
    quarantine_dir.mkdir(parents=True, exist_ok=True)

    # If corpus directory has no documents (e.g. newly mounted empty PVC in Kubernetes),
    # seed it from bundled corpus data
    if not any(corpus_path.glob("*.md")) and not any(corpus_path.glob("*.pdf")):
        for seed_dir in [Path("/corpus_seed"), Path("/app/data")]:
            if seed_dir.exists():
                shutil.copytree(seed_dir, corpus_path, dirs_exist_ok=True)
                break

    previous_state = {} if force_reindex else _load_index_state(state_file)
    discovered = discover(settings.corpus_dir)

    if not discovered:
        log("no documents found in corpus directory", corpus_dir=settings.corpus_dir)
        return 0

    verifier = DocumentVerifier(quarantine_dir=quarantine_dir)
    # Seed catalog with already-indexed docs so recency compares against existing corpus too
    catalog: dict[str, dict[str, Any]] = {}
    for prev_src, prev_info in previous_state.items():
        catalog[prev_src] = {
            "source": prev_src,
            "title": prev_info.get("title", prev_src),
            "doc_version": prev_info.get("doc_version", ""),
            "superseded": prev_info.get("superseded", False),
            "category": prev_info.get("category", Path(prev_src).stem),
            "char_count": prev_info.get("char_count", 0),
        }

    doc_metas: list[tuple[Path, str, bool, dict[str, Any]]] = []
    for path, doc_version, superseded in discovered:
        meta_fm = _front_matter(path) if path.suffix.lower() == ".md" else {}
        title = _extract_title(path, meta_fm)
        char_count = len(path.read_text(encoding="utf-8", errors="replace")) if path.suffix.lower() in {".md", ".txt", ".html", ".htm"} else 0
        meta = {
            "source": path.name,
            "title": title,
            "doc_version": doc_version,
            "superseded": superseded,
            "category": meta_fm.get("category", path.stem),
            "char_count": char_count,
        }
        catalog[path.name] = meta
        doc_metas.append((path, doc_version, superseded, meta))

    # A2 Requirement: Archive superseded docs BEFORE verification moves quarantined files,
    # and archive older existing documents superseded by a full newer edition in the incoming batch.
    for path, doc_version, superseded, meta in doc_metas:
        if not path.exists():
            continue
        cur_family = _normalize_doc_family(str(meta.get("category") or meta.get("title") or path.name))
        cur_chars = int(meta.get("char_count") or 0)
        is_older_in_catalog = any(
            other_src != path.name
            and _normalize_doc_family(str(om.get("category") or om.get("title") or other_src)) == cur_family
            and str(om.get("doc_version", "")) > str(doc_version)
            and (cur_chars == 0 or int(om.get("char_count") or 0) == 0 or int(om.get("char_count") or 0) >= 0.60 * cur_chars)
            for other_src, om in catalog.items()
        )
        if superseded or is_older_in_catalog:
            archive_target = archive_dir / path.name
            if not archive_target.exists():
                shutil.copy2(path, archive_target)
                log(
                    "archived superseded document",
                    source=path.name,
                    doc_version=doc_version,
                    archive=str(archive_target),
                )

    verified_docs: list[tuple[Path, Document, dict[str, Any]]] = []
    verifications = []

    # Stage 1 & A1: Extract and Verify
    for path, doc_version, superseded, meta in doc_metas:
        raw_doc = extract(str(path), doc_version, superseded)
        cleaned_doc = clean(raw_doc)

        if verify_enabled:
            v_res = verifier.verify(cleaned_doc, path, meta, catalog, do_quarantine=True)
            verifications.append(v_res)
            if not v_res.passed:
                log(
                    "document quarantined by verification stage",
                    source=path.name,
                    reasons=v_res.reasons,
                )
                continue

        verified_docs.append((path, cleaned_doc, meta))

    # Write verification report — use corpus-relative path so it survives on PVC
    if verifications:
        report_path = corpus_path / "verification_report.json"
        verifier.write_report(verifications, report_path)
        log(
            "verification report written",
            total=len(verifications),
            passed=sum(1 for v in verifications if v.passed),
            quarantined=sum(1 for v in verifications if v.quarantined),
            report=str(report_path),
        )

    # A2 Requirement: count chunks per document id and log orphan counts
    chunks_by_source: dict[str, int] = {
        s: d.get("chunk_count", 0) for s, d in previous_state.items()
    }
    if chunks_by_source:
        log("chunk_count_by_source (previous state)", counts=chunks_by_source)

    # Stage A2: Incremental Change Detection
    current_sources = {doc.source for _, doc, _ in verified_docs}
    new_state: dict[str, dict[str, Any]] = dict(previous_state)

    docs_to_embed: list[tuple[Path, Document, list[Chunk]]] = []
    chunks_to_embed: list[Chunk] = []
    sources_to_replace: list[str] = []

    for path, doc, meta in verified_docs:
        full_content = " ".join(p.text for p in doc.pages)
        content_hash = hashlib.sha256(full_content.encode("utf-8")).hexdigest()

        prev_entry = previous_state.get(doc.source)
        if prev_entry and prev_entry.get("sha256") == content_hash and not force_reindex:
            # Unchanged document: embed 0 chunks!
            continue

        # Document is either new or modified
        pieces = chunk(doc, settings.chunk_size, settings.chunk_overlap)
        log("chunked document", source=doc.source, chunks=len(pieces), modified=bool(prev_entry))
        docs_to_embed.append((path, doc, pieces))
        chunks_to_embed.extend(pieces)

        if prev_entry:
            sources_to_replace.append(doc.source)

        new_state[doc.source] = {
            "source": doc.source,
            "title": meta.get("title", doc.source),
            "category": meta.get("category", path.stem),
            "char_count": int(meta.get("char_count") or len(full_content)),
            "sha256": content_hash,
            "doc_version": doc.doc_version,
            "superseded": doc.superseded,
            "chunk_count": len(pieces),
            "last_indexed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    # Detect deleted documents (prevent orphan chunks in vector store)
    deleted_sources = [s for s in previous_state if s not in current_sources]
    for s in deleted_sources:
        log("deleted document detected; purging orphan chunks from vector store", source=s)
        new_state.pop(s, None)

    # Invalidate semantic cache if any updates occurred
    if chunks_to_embed or deleted_sources or sources_to_replace:
        try:
            import redis
            r_client = redis.Redis(host=os.environ.get("REDIS_HOST", "redis"), port=6379)
            r_client.flushdb()
            log("flushed semantic cache due to index change")
        except Exception:
            pass

    # A2 Requirement: Re-running on unchanged corpus must embed ZERO chunks
    if not chunks_to_embed and not deleted_sources and not sources_to_replace and not force_reindex:
        log("incremental update: unchanged corpus detected, embedded exactly 0 chunks", chunks_embedded=0)
        _save_index_state(state_file, new_state)
        return 0

    log(
        "incremental update plan",
        new_or_modified_docs=len(docs_to_embed),
        chunks_to_embed=len(chunks_to_embed),
        sources_to_replace=sources_to_replace,
        deleted_sources=deleted_sources,
    )

    if force_reindex:
        # Full store
        vectors = embed([c.text for c in chunks_to_embed], settings) if chunks_to_embed else []
        count = store(chunks_to_embed, vectors, settings)
    else:
        # Incremental store
        vectors = embed([c.text for c in chunks_to_embed], settings) if chunks_to_embed else []
        count = store_incremental(chunks_to_embed, vectors, sources_to_replace, deleted_sources, settings)

    # A2 Proof: query actual Chroma chunk counts per document ID and confirm 0 orphans for deleted sources
    try:
        client = get_client(settings)
        live_counts = {src: count_chunks_by_source(client, settings, src) for src in sorted(new_state)}
        orphan_counts = {src: count_chunks_by_source(client, settings, src) for src in deleted_sources}
        log("chroma chunk_count_by_source", counts=live_counts, orphan_counts=orphan_counts)
    except Exception:
        pass

    _save_index_state(state_file, new_state)
    log("index state saved", state_path=str(state_file), total_tracked=len(new_state))
    return count


def rollback_document(source: str, settings: IndexerSettings) -> bool:
    """Restore an archived superseded document (A2 rollback demo)."""
    corpus_path = Path(settings.corpus_dir)
    archive_file = corpus_path / "archive" / source
    target_file = corpus_path / source

    if not archive_file.exists():
        log("archive copy not found for rollback", source=source)
        return False

    shutil.copy2(archive_file, target_file)
    log("restored archived document, triggering incremental update (recency bypass)", source=source)
    run_pipeline(settings, force_reindex=False, verify_enabled=False)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Build or incrementally update the RAHBAR index (RAGOps A1 & A2).")
    parser.add_argument("--dummy", action="store_true", help="write three fake chunks")
    parser.add_argument("--force-reindex", action="store_true", help="perform clean full re-index")
    parser.add_argument("--incremental", action="store_true", help="run incremental delta update (default)")
    parser.add_argument("--rollback", type=str, help="rollback and restore an archived document")
    args = parser.parse_args()

    settings = get_settings()
    log(
        "indexer starting",
        dummy=args.dummy,
        embed_model=settings.embed_model,
        collection=settings.collection,
        chroma=f"{settings.chroma_host}:{settings.chroma_port}",
        pod=os.environ.get("HOSTNAME", "-"),
    )
    started = time.perf_counter()

    try:
        if args.dummy:
            from .dummy import write_dummy_index
            from .store import get_client

            count = write_dummy_index(settings, get_client(settings))
        elif args.rollback:
            success = rollback_document(args.rollback, settings)
            count = 1 if success else 0
        else:
            count = run_pipeline(settings, force_reindex=args.force_reindex)
    except NotImplementedError as exc:
        log("indexer stage not implemented yet", error=str(exc))
        return 2

    log("indexer finished", chunks=count, seconds=round(time.perf_counter() - started, 1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
