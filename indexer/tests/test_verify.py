"""Unit tests for A1 Verification Stage (indexer/pipeline/verify.py)."""

from __future__ import annotations

from pathlib import Path

from pipeline.models import Document, Page
from pipeline.verify import (
    DocumentVerifier,
    check_completeness,
    check_quality,
    check_recency,
    check_uniqueness,
    compute_sha256,
)


def test_quality_check_flags_empty_and_garbled() -> None:
    empty_doc = Document(source="empty.md", doc_version="2026-06", superseded=False, pages=[Page("empty.md", 1, "   ")])
    res_empty = check_quality(empty_doc, "")
    assert res_empty.passed is False
    assert "empty" in res_empty.reason.lower()

    garbled_text = "Valid header\n" + ("\ufffd\x00\x01\ufffd" * 20)
    garbled_doc = Document(source="garbled.md", doc_version="2026-06", superseded=False, pages=[Page("garbled.md", 1, garbled_text)])
    res_garbled = check_quality(garbled_doc, garbled_text)
    assert res_garbled.passed is False
    assert "garbled" in res_garbled.reason.lower() or "replacement" in res_garbled.reason.lower()

    clean_text = "Clause 1.21: Students must maintain at least 80% attendance in all courses."
    clean_doc = Document(source="clean.md", doc_version="2026-06", superseded=False, pages=[Page("clean.md", 1, clean_text)])
    res_clean = check_quality(clean_doc, clean_text)
    assert res_clean.passed is True


def test_completeness_check_flags_missing_metadata_and_truncation() -> None:
    doc = Document(source="test.md", doc_version="2026-06", superseded=False, pages=[Page("test.md", 1, "Some valid content.")])

    # Missing title
    res_no_title = check_completeness(doc, "Some valid content.", {"source": "test.md", "title": ""})
    assert res_no_title.passed is False
    assert "title" in res_no_title.reason

    # Truncation marker
    truncated_text = "Students who fail prerequisite cannot [TRUNCATED]"
    res_trunc = check_completeness(doc, truncated_text, {"source": "test.md", "title": "Prereq Policy", "doc_version": "2026"})
    assert res_trunc.passed is False
    assert "truncation" in res_trunc.reason.lower()

    # Complete metadata
    res_ok = check_completeness(doc, "Complete rule body.", {"source": "test.md", "title": "Prereq Policy", "doc_version": "2026-06"})
    assert res_ok.passed is True


def test_recency_check_flags_superseded_version() -> None:
    old_doc = Document(source="academic-rules-2023.md", doc_version="2023-08", superseded=False, pages=[Page("academic-rules-2023.md", 1, "Old rules")])
    catalog = {
        "academic-rules-2023.md": {"title": "Academic Rules", "doc_version": "2023-08"},
        "academic-rules-2026.md": {"title": "Academic Rules", "doc_version": "2026-06"},
    }

    res_old = check_recency(old_doc, {"title": "Academic Rules", "doc_version": "2023-08"}, catalog)
    assert res_old.passed is False
    assert "supersedes" in res_old.reason.lower()

    # Also catches docs without explicit category when normalized filename family matches
    no_cat_doc = Document(source="academic-rules-2023.md", doc_version="2023", superseded=False, pages=[Page("academic-rules-2023.md", 1, "Old rules")])
    no_cat_catalog = {
        "academic-rules-2023.md": {"doc_version": "2023", "category": "academic-rules-2023"},
        "academic-rules-2026.md": {"doc_version": "2026", "category": "academic-rules-2026"},
    }
    res_stem = check_recency(no_cat_doc, {"doc_version": "2023", "category": "academic-rules-2023"}, no_cat_catalog)
    assert res_stem.passed is False


def test_uniqueness_check_flags_exact_and_near_duplicates() -> None:
    text_a = "Clause 1. Route Eligibility: All registered students may use the campus bus."
    hash_a = compute_sha256(text_a)
    seen_hashes = {hash_a: "doc_a.md"}
    seen_texts = {"doc_a.md": text_a}

    doc_b = Document(source="doc_b.md", doc_version="2026", superseded=False, pages=[Page("doc_b.md", 1, text_a)])
    res_exact = check_uniqueness(doc_b, text_a, hash_a, seen_hashes, seen_texts)
    assert res_exact.passed is False
    assert "exact duplicate" in res_exact.reason.lower()

    # Near duplicate with 95% word overlap
    text_near = "Clause 1. Route Eligibility: All registered bachelor students may use the campus bus."
    hash_near = compute_sha256(text_near)
    res_near = check_uniqueness(doc_b, text_near, hash_near, seen_hashes, seen_texts)
    assert res_near.passed is False
    assert "near-duplicate" in res_near.reason.lower()


def test_document_verifier_moves_file_to_quarantine(tmp_path: Path) -> None:
    quarantine = tmp_path / "quarantine"
    corpus_dir = tmp_path / "corpus"
    quarantine.mkdir()
    corpus_dir.mkdir()

    bad_file = corpus_dir / "bad.md"
    bad_file.write_text("empty")

    bad_doc = Document(source="bad.md", doc_version="unknown", superseded=False, pages=[Page("bad.md", 1, "empty")])
    verifier = DocumentVerifier(quarantine_dir=quarantine)
    res = verifier.verify(bad_doc, bad_file, {"source": "bad.md", "title": ""}, {}, do_quarantine=True)

    assert res.passed is False
    assert res.quarantined is True
    assert (quarantine / "bad.md").exists()
    assert not bad_file.exists()


def test_small_amendment_does_not_supersede_full_handbook() -> None:
    handbook_text = "Clause 1.21 Attendance ... " + ("detail " * 400)
    amendment_text = "Clause 1.21 Updated attendance 85%."
    handbook = Document(source="Academic_Rules_Handbook_2026.md", doc_version="2026-06", superseded=False, pages=[Page("Academic_Rules_Handbook_2026.md", 1, handbook_text)])
    catalog = {
        "Academic_Rules_Handbook_2026.md": {"title": "Academic Rules Handbook", "category": "Academic Rules Handbook", "doc_version": "2026-06", "char_count": len(handbook_text)},
        "doc6_newer_version.md": {"title": "Academic Rules Handbook", "category": "Academic Rules Handbook", "doc_version": "2027-06", "char_count": len(amendment_text)},
    }
    res = check_recency(handbook, catalog["Academic_Rules_Handbook_2026.md"], catalog)
    assert res.passed is True


def test_superseded_2023_does_not_quarantine_2026_as_near_duplicate(tmp_path: Path, monkeypatch: object) -> None:
    import pipeline.verify as verify_mod

    # Simulate Ollama returning high similarity (>= 0.92) between 2023 and 2026 editions
    monkeypatch.setattr(verify_mod, "_embedding_similarity", lambda a, b: 0.96)  # type: ignore[attr-defined]

    quarantine = tmp_path / "quarantine"
    corpus_dir = tmp_path / "corpus"
    quarantine.mkdir()
    corpus_dir.mkdir()

    f23 = corpus_dir / "academic-rules-2023.md"
    f26 = corpus_dir / "academic-rules-2026.md"
    f23.write_text("Academic Rules 2023 attendance 75%")
    f26.write_text("Academic Rules 2026 attendance 80%")

    doc23 = Document(source="academic-rules-2023.md", doc_version="2023", superseded=True, pages=[Page("academic-rules-2023.md", 1, "Academic Rules 2023 attendance 75%.")])
    doc26 = Document(source="academic-rules-2026.md", doc_version="2026", superseded=False, pages=[Page("academic-rules-2026.md", 1, "Academic Rules 2026 attendance 80%.")])

    catalog = {
        "academic-rules-2023.md": {"title": "Academic Rules", "category": "academic-rules-2023", "doc_version": "2023", "superseded": True, "char_count": 300},
        "academic-rules-2026.md": {"title": "Academic Rules", "category": "academic-rules-2026", "doc_version": "2026", "superseded": False, "char_count": 350},
    }

    verifier = DocumentVerifier(quarantine_dir=quarantine)
    res23 = verifier.verify(doc23, f23, catalog["academic-rules-2023.md"], catalog, do_quarantine=True)
    res26 = verifier.verify(doc26, f26, catalog["academic-rules-2026.md"], catalog, do_quarantine=True)

    assert res23.passed is False
    assert res26.passed is True
    assert f26.exists()
