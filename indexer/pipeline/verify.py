"""A1. Verification stage (RAGOps paper 4.2.1 to 4.2.4).

Runs after extraction/ingestion and before chunking.
For every document it records pass or fail, with a reason, for each of four checks:
1. quality: empty, garbled or failed extraction
2. completeness: required metadata present (source, title, date/version, page count; text not truncated)
3. recency: a newer version of the same document is detected
4. uniqueness: exact duplicates by hash, near-duplicates by content/embedding similarity

Documents that fail any check are quarantined and not indexed.
Outputs a structured verification report per run.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .models import Document


@dataclass
class CheckResult:
    check_name: str
    passed: bool
    reason: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class DocumentVerification:
    source: str
    file_path: str
    passed: bool
    checks: dict[str, CheckResult] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    quarantined: bool = False
    quarantine_path: str | None = None
    sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "file_path": self.file_path,
            "passed": self.passed,
            "quarantined": self.quarantined,
            "quarantine_path": self.quarantine_path,
            "sha256": self.sha256,
            "reasons": self.reasons,
            "checks": {k: asdict(v) for k, v in self.checks.items()},
        }


@dataclass
class VerificationReport:
    timestamp: str
    total_documents: int
    passed_count: int
    quarantined_count: int
    documents: list[DocumentVerification] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "total_documents": self.total_documents,
            "passed_count": self.passed_count,
            "quarantined_count": self.quarantined_count,
            "documents": [doc.to_dict() for doc in self.documents],
        }


def compute_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _is_garbled(text: str) -> tuple[bool, float, str]:
    """Inspect text for corruption: high ratio of non-printable or replacement chars."""
    if not text.strip():
        return True, 1.0, "text is completely empty"

    # Check for unicode replacement characters or literal replacement markers
    replacement_count = (
        text.count("\ufffd")
        + text.count("\\ufffd")
        + text.count("\\x00")
        + text.count("\x00")
    )
    if replacement_count >= 3:
        return True, replacement_count / len(text), f"contains {replacement_count} replacement/binary characters (corrupted encoding)"

    # Check non-ascii or non-printable glyph ratio
    printable_count = sum(1 for ch in text if ch.isprintable() or ch in "\n\r\t")
    non_printable_ratio = (len(text) - printable_count) / max(len(text), 1)
    if non_printable_ratio > 0.15:
        return True, non_printable_ratio, f"high non-printable character ratio: {non_printable_ratio:.2%}"

    # Check for nonsense repetitive symbols or low alphanumeric density
    alphanumeric_count = sum(1 for ch in text if ch.isalnum())
    if len(text) > 80 and alphanumeric_count / len(text) < 0.30:
        return True, alphanumeric_count / len(text), "abnormally low alphanumeric character ratio (garbled extraction)"

    return False, 0.0, "clean readable text"


def check_quality(doc: Document, full_text: str) -> CheckResult:
    """Check 1: quality - empty, garbled or failed extraction."""
    if not full_text or len(full_text.strip()) < 30:
        return CheckResult(
            check_name="quality",
            passed=False,
            reason="Empty or near-empty text extraction (< 30 characters)",
            details={"char_count": len(full_text.strip())},
        )

    garbled, ratio, reason = _is_garbled(full_text)
    if garbled:
        return CheckResult(
            check_name="quality",
            passed=False,
            reason=f"Garbled or corrupted extraction: {reason}",
            details={"anomaly_ratio": ratio},
        )

    return CheckResult(
        check_name="quality",
        passed=True,
        reason="Quality checks passed: text is non-empty and well-formed",
        details={"char_count": len(full_text)},
    )


def check_completeness(doc: Document, full_text: str, metadata: dict[str, Any]) -> CheckResult:
    """Check 2: completeness - required metadata present; text not truncated."""
    missing: list[str] = []

    # Required metadata keys: source, title, date/version, page count
    source = metadata.get("source") or doc.source
    if not source:
        missing.append("source")

    title = metadata.get("title")
    if not title or str(title).strip() in {"", "None", "unknown"}:
        missing.append("title")

    version_or_date = metadata.get("doc_version") or metadata.get("date") or doc.doc_version
    if not version_or_date or str(version_or_date).strip().lower() in {"", "none", "unknown"}:
        missing.append("date_or_version")

    page_count = len(doc.pages)
    if page_count < 1:
        missing.append("page_count")

    if missing:
        return CheckResult(
            check_name="completeness",
            passed=False,
            reason=f"Missing mandatory metadata fields: {', '.join(missing)}",
            details={"missing_fields": missing},
        )

    # Check for truncation markers
    truncation_markers = ["[TRUNCATED]", "<!-- TRUNCATED -->", "...[FILE CUT OFF]", "[CORRUPT_EOF]"]
    for marker in truncation_markers:
        if marker in full_text:
            return CheckResult(
                check_name="completeness",
                passed=False,
                reason=f"Detected deliberate or unexpected truncation marker: '{marker}'",
                details={"marker": marker},
            )

    return CheckResult(
        check_name="completeness",
        passed=True,
        reason="Completeness checks passed: all mandatory metadata present and text intact",
        details={"page_count": page_count, "title": title, "version": version_or_date},
    )


def _normalize_doc_family(name: str) -> str:
    """Normalize category/title/stem into a canonical document family key for version matching."""
    s = name.lower().strip()
    # Strip extension
    s = re.sub(r"\.(pdf|md|html|htm|txt)$", "", s)
    # Strip parenthetical edition labels like "(2023 edition)" or "(revised 2027)"
    s = re.sub(r"\([^)]*\)", " ", s)
    # Remove university prefix / separators / standalone month & 4-digit year tokens
    s = re.sub(r"[_\-]+", " ", s)
    s = re.sub(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|edition|revised|rev|superseded|doc\d+)\b", " ", s)
    s = re.sub(r"\b20\d{2}\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def check_recency(doc: Document, metadata: dict[str, Any], corpus_catalog: dict[str, dict[str, Any]]) -> CheckResult:
    """Check 3: recency - a newer version of the same document or superseded flag is detected."""
    current_version = str(metadata.get("doc_version") or doc.doc_version or "")
    if doc.superseded or str(metadata.get("superseded", "")).lower() == "true":
        return CheckResult(
            check_name="recency",
            passed=False,
            reason=f"Document is marked superseded (version {current_version})",
            details={"superseded": True, "current_version": current_version},
        )

    candidates = [
        _normalize_doc_family(str(v))
        for v in (metadata.get("category"), metadata.get("title"), doc.source)
        if v
    ]
    candidates = [c for c in candidates if c]

    for other_source, other_meta in corpus_catalog.items():
        if other_source == doc.source:
            continue
        other_candidates = {
            _normalize_doc_family(str(v))
            for v in (other_meta.get("category"), other_meta.get("title"), other_source)
            if v
        } - {""}
        if any(c in other_candidates for c in candidates):
            other_version = str(other_meta.get("doc_version", ""))
            if other_version and current_version and other_version > current_version:
                # A small amendment/errata (< 60% of current doc size) must not supersede
                # and wipe out an entire multi-clause handbook.
                cur_chars = int(metadata.get("char_count") or len(" ".join(p.text for p in doc.pages)) or 0)
                other_chars = int(other_meta.get("char_count") or 0)
                if cur_chars > 0 and other_chars > 0 and other_chars < 0.60 * cur_chars:
                    continue
                return CheckResult(
                    check_name="recency",
                    passed=False,
                    reason=f"Newer version detected: '{other_source}' (version {other_version}) supersedes this document ({current_version})",
                    details={"newer_source": other_source, "newer_version": other_version, "current_version": current_version},
                )

    return CheckResult(
        check_name="recency",
        passed=True,
        reason="Recency check passed: document is current or baseline version",
        details={"version": current_version},
    )


def _token_jaccard(text1: str, text2: str) -> float:
    """Compute token Jaccard similarity for near-duplicate detection."""
    tokens1 = set(re.findall(r"\w+", text1.lower()))
    tokens2 = set(re.findall(r"\w+", text2.lower()))
    if not tokens1 or not tokens2:
        return 0.0
    intersection = len(tokens1 & tokens2)
    union = len(tokens1 | tokens2)
    return intersection / union


def _embedding_similarity(text1: str, text2: str) -> float:
    """Compute cosine similarity via Ollama nomic-embed-text; fallback to token Jaccard.

    The PDF (section 4.2.4) requires embedding-based near-duplicate detection.
    We call the Ollama HTTP API (default http://localhost:11434) so that the same
    model used for indexing is also used here.  When Ollama is unavailable (CI,
    offline) we fall back to token Jaccard so the pipeline still runs.
    """
    def _cosine(a: list[float], b: list[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        if na == 0.0 or nb == 0.0:
            return 0.0
        return dot / (na * nb)

    ollama_host = os.environ.get("OLLAMA_HOST") or os.environ.get("OLLAMA_URL") or "http://localhost:11434"
    url = f"{ollama_host.rstrip('/')}/api/embeddings"

    def _embed(text: str) -> list[float] | None:
        body = json.dumps({"model": "nomic-embed-text", "prompt": text}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
                data = json.loads(resp.read())
                return data.get("embedding") or []
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return None

    v1 = _embed(text1[:2000])
    v2 = _embed(text2[:2000])
    if v1 and v2 and len(v1) == len(v2):
        return _cosine(v1, v2)
    # Fallback: token Jaccard
    return _token_jaccard(text1, text2)


def check_uniqueness(
    doc: Document,
    full_text: str,
    doc_hash: str,
    seen_hashes: dict[str, str],
    seen_texts: dict[str, str],
    seen_metas: dict[str, dict[str, Any]] | None = None,
    current_meta: dict[str, Any] | None = None,
) -> CheckResult:
    """Check 4: uniqueness - exact duplicates by hash, near-duplicates by content similarity."""
    # 1. Exact duplicate check by SHA-256
    if doc_hash in seen_hashes:
        dupe_source = seen_hashes[doc_hash]
        return CheckResult(
            check_name="uniqueness",
            passed=False,
            reason=f"Exact duplicate detected: identical SHA-256 hash to '{dupe_source}'",
            details={"duplicate_of": dupe_source, "hash": doc_hash},
        )

    cur_meta = current_meta or {}
    cur_ver = str(cur_meta.get("doc_version") or doc.doc_version or "")
    cur_fams = {
        _normalize_doc_family(str(v))
        for v in (cur_meta.get("category"), cur_meta.get("title"), doc.source)
        if v
    } - {""}

    # 2. Near duplicate check by embedding cosine similarity (>= 0.92), fallback to token Jaccard
    for other_source, other_text in seen_texts.items():
        if seen_metas and other_source in seen_metas:
            om = seen_metas[other_source]
            other_ver = str(om.get("doc_version") or "")
            other_fams = {
                _normalize_doc_family(str(v))
                for v in (om.get("category"), om.get("title"), other_source)
                if v
            } - {""}
            # Different editions of the same policy document (e.g. 2023 vs 2026) are version
            # updates handled by check_recency, not near-duplicates.
            if cur_ver and other_ver and cur_ver != other_ver and (cur_fams & other_fams):
                continue

        similarity = _embedding_similarity(full_text, other_text)
        if similarity >= 0.92:
            return CheckResult(
                check_name="uniqueness",
                passed=False,
                reason=f"Near-duplicate detected: {similarity:.1%} embedding similarity to '{other_source}'",
                details={"near_duplicate_of": other_source, "similarity": round(similarity, 4)},
            )

    return CheckResult(
        check_name="uniqueness",
        passed=True,
        reason="Uniqueness check passed: document is unique in hash and content",
        details={"hash": doc_hash},
    )


class DocumentVerifier:
    """Orchestrates document verification and quarantine routing."""

    def __init__(self, quarantine_dir: str | Path = "corpus/quarantine") -> None:
        self.quarantine_dir = Path(quarantine_dir)
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        self.seen_hashes: dict[str, str] = {}  # hash -> source
        self.seen_texts: dict[str, str] = {}   # source -> full_text
        self.seen_metas: dict[str, dict[str, Any]] = {}

    def verify(
        self,
        doc: Document,
        file_path: Path | str,
        metadata: dict[str, Any],
        corpus_catalog: dict[str, dict[str, Any]],
        do_quarantine: bool = True,
    ) -> DocumentVerification:
        full_text = " ".join(p.text for p in doc.pages)
        doc_hash = compute_sha256(full_text)
        file_path_obj = Path(file_path)

        # Execute 4 checks
        r_quality = check_quality(doc, full_text)
        r_completeness = check_completeness(doc, full_text, metadata)
        r_recency = check_recency(doc, metadata, corpus_catalog)
        r_uniqueness = check_uniqueness(
            doc,
            full_text,
            doc_hash,
            self.seen_hashes,
            self.seen_texts,
            seen_metas=self.seen_metas,
            current_meta=metadata,
        )

        checks = {
            "quality": r_quality,
            "completeness": r_completeness,
            "recency": r_recency,
            "uniqueness": r_uniqueness,
        }

        reasons = [c.reason for c in checks.values() if not c.passed]
        passed = len(reasons) == 0

        quarantined = False
        quarantine_target: str | None = None

        if not passed:
            if do_quarantine and file_path_obj.exists():
                quarantine_target = str(self.quarantine_dir / file_path_obj.name)
                shutil.move(str(file_path_obj), quarantine_target)
                quarantined = True

        # Only register valid, current (non-superseded, well-formed) documents in the seen
        # pool so quarantined/superseded editions (e.g. 2023) never poison newer editions (2026).
        if r_quality.passed and r_completeness.passed and r_recency.passed:
            if doc_hash not in self.seen_hashes:
                self.seen_hashes[doc_hash] = doc.source
            if doc.source not in self.seen_texts and full_text.strip():
                self.seen_texts[doc.source] = full_text
                self.seen_metas[doc.source] = metadata

        return DocumentVerification(
            source=doc.source,
            file_path=str(file_path),
            passed=passed,
            checks=checks,
            reasons=reasons,
            quarantined=quarantined,
            quarantine_path=quarantine_target,
            sha256=doc_hash,
        )

    def write_report(self, verifications: list[DocumentVerification], output_path: str | Path) -> VerificationReport:
        passed_count = sum(1 for v in verifications if v.passed)
        quarantined_count = sum(1 for v in verifications if v.quarantined)
        report = VerificationReport(
            timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            total_documents=len(verifications),
            passed_count=passed_count,
            quarantined_count=quarantined_count,
            documents=verifications,
        )
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
        return report
