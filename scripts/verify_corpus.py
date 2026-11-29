#!/usr/bin/env python3
"""Run verification stage A1 over a corpus directory and output verification report."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

# Add indexer and api to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR / "indexer"))

from pipeline.clean import clean  # noqa: E402
from pipeline.extract import extract  # noqa: E402
from pipeline.run import discover  # noqa: E402
from pipeline.verify import DocumentVerifier  # noqa: E402


def run_verification(corpus_dir: str, output_report: str, quarantine_dir: str = "corpus/quarantine") -> int:
    corpus_path = Path(corpus_dir)
    if not corpus_path.exists():
        print(f"Error: Corpus directory '{corpus_dir}' does not exist.", file=sys.stderr)
        return 1

    docs_info = discover(str(corpus_path))
    if not docs_info:
        print(f"No documents found in '{corpus_dir}'.")
        return 0

    print("\n========================================================")
    print("  RAHBAR RAGOps: Corpus Verification Stage (A1)")
    print(f"  Target Corpus: {corpus_dir} ({len(docs_info)} files)")
    print(f"  Quarantine Dir: {quarantine_dir}")
    print("========================================================\n")

    from pipeline.run import _extract_title, _front_matter

    verifier = DocumentVerifier(quarantine_dir=quarantine_dir)
    catalog: dict[str, dict[str, Any]] = {}
    doc_metas: list[tuple[Path, str, bool, dict[str, Any]]] = []
    for path, doc_version, superseded in docs_info:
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

    verifications = []
    for path, doc_version, superseded, meta in doc_metas:
        raw_doc = extract(str(path), doc_version, superseded)
        cleaned_doc = clean(raw_doc)
        v = verifier.verify(cleaned_doc, path, meta, catalog, do_quarantine=True)
        verifications.append(v)

        status_str = "QUARANTINED" if v.quarantined else ("PASSED" if v.passed else "FLAGGED")
        color_code = "\033[92m" if v.passed else "\033[91m"
        reset_code = "\033[0m"

        print(f"[{color_code}{status_str:11s}{reset_code}] {v.source:35s}")
        for check_name, res in v.checks.items():
            mark = "✓" if res.passed else "✗"
            print(f"    - {check_name:12s}: {mark} {res.reason}")
        if v.reasons:
            print(f"    ! Quarantine Reason: {'; '.join(v.reasons)}")
        print()

    report = verifier.write_report(verifications, output_report)

    print("--------------------------------------------------------")
    print(f"Total Documents: {report.total_documents}")
    print(f"Passed:          {report.passed_count}")
    print(f"Quarantined:     {report.quarantined_count}")
    print(f"Report written:  {output_report}")
    print("--------------------------------------------------------\n")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run A1 verification checks on a corpus directory.")
    parser.add_argument("--corpus", default="corpus", help="Corpus directory to verify")
    parser.add_argument("--output", default="eval/results/verification_report.json", help="Output JSON report path")
    parser.add_argument("--quarantine", default="corpus/quarantine", help="Quarantine directory")
    args = parser.parse_args()

    return run_verification(args.corpus, args.output, args.quarantine)


if __name__ == "__main__":
    sys.exit(main())
