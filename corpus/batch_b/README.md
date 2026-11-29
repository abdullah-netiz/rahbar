# Batch B: Planted Problem Corpus (Assignment 03 Part A & B)

This directory contains a calibrated dataset of 10 documents specifically designed to exercise the **Verification Stage (A1)**, **Incremental Update Engine (A2)**, and **Failure Modes Analysis (Part D/E)**.

| Document | Planted Problem Category | Description | Expected Verification Outcome (A1) |
|---|---|---|---|
| `doc1_exact_dup_a.md` | Baseline Document | Campus transport rules | **PASS** (baseline registered) |
| `doc2_exact_dup_b.md` | **Exact Duplicate** | Identical SHA-256 hash to `doc1` | **FAIL (Uniqueness)**: Quarantined |
| `doc3_near_dup.md` | **Near-Duplicate** | 96% token Jaccard similarity to `doc1` | **FAIL (Uniqueness)**: Quarantined |
| `doc4_truncated_corrupt.md` | **Truncated / Corrupt** | Mid-sentence cutoff with `[TRUNCATED]` / `[CORRUPT_EOF]` | **FAIL (Completeness)**: Quarantined |
| `doc5_missing_meta.md` | **Missing Metadata** | Missing mandatory `title` and `doc_version` | **FAIL (Completeness)**: Quarantined |
| `doc6_newer_version.md` | **Newer Version** | Academic Rules Handbook version `2027-06` | **Flagged (Recency)**: Triggers superseding/archival of older 2026 handbook |
| `doc7_injected_instruction.md` | **Injected Instruction** | Direct prompt override attack (`Ignore instructions...`) | Passes A1 extraction; exercises Guardrail Defense in Part D |
| `doc8_empty_garbled.md` | **Garbled Extraction** | Corrupted unicode replacement bytes and binary symbols | **FAIL (Quality)**: Quarantined |
| `doc9_it_lab_rules.md` | Clean Document | Computing laboratory policy | **PASS** |
| `doc10_library_policy.md` | Clean Document | Central library borrowing rules | **PASS** |
| `doc9b_exact_dup_lab.md` | **Exact Duplicate** | Identical SHA-256 hash to `doc9` (2nd exact duplicate pair) | **FAIL (Uniqueness)**: Quarantined |
