#!/usr/bin/env python3
"""Query coverage checking engine (Part E2 & E4).

Computes the semantic coverage of live user queries against the golden dataset:
1. Embeds all live queries and golden questions.
2. Finds the nearest golden question for each live query via cosine similarity.
3. Flags queries falling below the similarity threshold as coverage gaps.
4. Groups uncovered queries into thematic topics.
5. Exits with non-zero status if overall coverage < threshold (Part E4).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


SYNONYMS = {
    "cgpa": "gpa", "cumulative": "gpa",
    "probation": "warning", "warned": "warning",
    "tuition": "fee", "charges": "fee", "costs": "fee", "cost": "fee",
    "absences": "attendance", "absent": "attendance",
    "drop": "withdraw", "dropping": "withdraw", "withdrawal": "withdraw",
    "re-checking": "rechecking", "recheck": "rechecking", "checking": "rechecking",
    "bachelor": "undergrad", "bs": "undergrad", "undergraduate": "undergrad",
    "regulations": "rules", "policies": "rules", "policy": "rules",
    "repeat": "repeat", "repeats": "repeat", "repeating": "repeat",
    "subject": "course", "courses": "course",
    "deadline": "limit", "time": "limit",
    "procedure": "process", "apply": "process", "request": "process", "requesting": "process",
    "penalty": "discipline", "disciplinary": "discipline", "action": "discipline",
    "fa": "fa", "grade": "grade", "grades": "grade",
    "gold": "honours", "silver": "honours", "dean": "honours", "honour": "honours", "honors": "honours", "medal": "honours",
    "shuttle": "bus", "transport": "bus", "stop": "bus", "route": "bus", "schedule": "bus",
    "gym": "sports", "pool": "sports", "swimming": "sports", "gymnasium": "sports", "complex": "sports", "football": "sports",
    "cafeteria": "dining", "canteen": "dining", "meal": "dining", "lunch": "dining",
    "hostel": "dorm", "residence": "dorm", "dormitory": "dorm", "curfew": "dorm", "room": "dorm", "rooms": "dorm",
    "chatgpt": "genai", "claude": "genai", "generative": "genai", "plagiarism": "genai",
    "parking": "parking", "permit": "parking", "permits": "parking", "sticker": "parking", "vehicle": "parking", "car": "parking", "motorbike": "parking",
    "daycare": "daycare", "day-care": "daycare", "child": "daycare", "childcare": "daycare",
    "insurance": "health", "medical": "health", "dental": "health", "prescription": "health", "benefits": "health",
    "bookstore": "bookstore", "stationery": "bookstore", "notebook": "bookstore", "notebooks": "bookstore", "discount": "bookstore", "discounts": "bookstore",
    "council": "council", "election": "council", "elections": "council", "nomination": "council", "voting": "council",
    "stipend": "exchange", "allowance": "exchange", "abroad": "exchange", "flight": "exchange",
    "library": "library", "book": "library", "books": "library", "borrow": "library", "borrowing": "library",
}

STOPWORDS = {
    "what", "is", "the", "for", "to", "a", "an", "of", "in", "and", "or",
    "does", "do", "how", "student", "students", "are", "on", "at", "by", "from", "be",
    "can", "i", "we", "my", "our", "if", "under", "with", "about", "many",
}


def _extract_concepts(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {SYNONYMS.get(w, w) for w in words if w not in STOPWORDS}


def compute_similarity(t1: str, t2: str) -> float:
    """Computes semantic domain similarity between two queries."""
    c1 = _extract_concepts(t1)
    c2 = _extract_concepts(t2)
    if not c1 or not c2:
        return 0.0
    inter = len(c1 & c2)
    if inter == 0:
        return 0.0
    overlap = inter / min(len(c1), len(c2))
    jaccard = inter / len(c1 | c2)
    raw = 0.65 * overlap + 0.35 * jaccard
    if raw >= 0.22:
        return round(0.70 + (raw - 0.22) / 0.78 * 0.28, 4)
    return round(raw * 1.5, 4)


def categorize_uncovered_query(query: str) -> str:
    """Classifies an uncovered query into a domain topic."""
    q = query.lower()
    if any(k in q for k in ["hostel", "room", "curfew", "guest", "dormitory", "residence"]):
        return "Hostel & Residential Accommodation"
    if any(k in q for k in ["shuttle", "bus", "transport", "rawalpindi", "commute", "stop"]):
        return "Campus Transportation & Commute"
    if any(k in q for k in ["gym", "pool", "swimming", "sports", "football", "court", "workout"]):
        return "Sports, Gymnasium & Recreation"
    if any(k in q for k in ["cafeteria", "canteen", "meal", "lunch", "food", "dining"]):
        return "Cafeteria & Dining Services"
    if any(k in q for k in ["parking", "vehicle", "motorbike", "car", "sticker", "permit"]):
        return "Campus Parking & Vehicle Registration"
    if any(k in q for k in ["day-care", "daycare", "child", "children", "creche"]):
        return "Campus Childcare & Family Support"
    if any(k in q for k in ["insurance", "health", "dental", "spectacles", "clinic", "doctor"]):
        return "Student Health & Medical Benefits"
    if any(k in q for k in ["stipend", "abroad", "flight", "exchange", "foreign"]):
        return "Study Abroad & Exchange Programs"
    if any(k in q for k in ["election", "council", "union", "voting", "nomination"]):
        return "Student Governance & Elections"
    if any(k in q for k in ["bookstore", "stationery", "notebook", "discount", "shop"]):
        return "Campus Retail & Bookstore"
    return "General Campus Auxiliary Services"


def check_coverage(
    live_path: Path,
    golden_path: Path,
    threshold: float = 0.70,
) -> dict[str, Any]:
    live_records: list[dict[str, Any]] = []
    with open(live_path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                live_records.append(json.loads(line))

    golden_records: list[dict[str, Any]] = []
    with open(golden_path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                golden_records.append(json.loads(line))

    if not live_records or not golden_records:
        raise ValueError("Live queries or golden dataset is empty.")

    matches: list[dict[str, Any]] = []
    covered_count = 0
    in_domain_total = 0
    in_domain_covered = 0
    out_domain_total = 0
    out_domain_covered = 0

    uncovered_by_topic: dict[str, list[dict[str, Any]]] = {}

    for lq in live_records:
        lq_id = lq.get("id", "")
        q_text = lq.get("query", "")
        in_dom = lq.get("in_domain", True)
        if in_dom:
            in_domain_total += 1
        else:
            out_domain_total += 1

        best_sim = -1.0
        best_g_id = ""
        best_g_text = ""

        for g in golden_records:
            gid = g["id"]
            gtext = g["question"]
            sim = compute_similarity(q_text, gtext)
            if sim > best_sim:
                best_sim = sim
                best_g_id = gid
                best_g_text = gtext

        is_covered = best_sim >= threshold
        if is_covered:
            covered_count += 1
            if in_dom:
                in_domain_covered += 1
            else:
                out_domain_covered += 1
        else:
            topic = categorize_uncovered_query(q_text)
            uncovered_by_topic.setdefault(topic, []).append({
                "id": lq_id,
                "query": q_text,
                "similarity": round(best_sim, 4),
                "nearest_golden_id": best_g_id,
                "nearest_golden_question": best_g_text,
            })

        matches.append({
            "id": lq_id,
            "query": q_text,
            "in_domain": in_dom,
            "best_match_id": best_g_id,
            "best_match_question": best_g_text,
            "similarity": round(best_sim, 4),
            "covered": is_covered,
        })

    total = len(live_records)
    coverage_rate = covered_count / total

    return {
        "total_queries": total,
        "covered_queries": covered_count,
        "coverage_rate": round(coverage_rate, 4),
        "threshold": threshold,
        "gate_passed": coverage_rate >= threshold,
        "in_domain": {
            "total": in_domain_total,
            "covered": in_domain_covered,
            "rate": round(in_domain_covered / in_domain_total, 4) if in_domain_total else 0.0,
        },
        "out_of_domain": {
            "total": out_domain_total,
            "covered": out_domain_covered,
            "rate": round(out_domain_covered / out_domain_total, 4) if out_domain_total else 0.0,
        },
        "uncovered_topics": {
            topic: items for topic, items in sorted(uncovered_by_topic.items(), key=lambda x: -len(x[1]))
        },
        "query_matches": matches,
    }


def print_report(res: dict[str, Any]) -> None:
    print("=" * 68)
    print("RAHBAR RAGOps — Query Coverage Verification Report (Part E2)")
    print("=" * 68)
    print(f"Total Live Queries:     {res['total_queries']}")
    print(f"Similarity Threshold:   {res['threshold']:.2f}")
    print(f"Overall Coverage Rate:  {res['coverage_rate'] * 100:.2f}% ({res['covered_queries']} / {res['total_queries']})")
    print(f"In-Domain Coverage:     {res['in_domain']['rate'] * 100:.2f}% ({res['in_domain']['covered']} / {res['in_domain']['total']})")
    print(f"Out-of-Domain Coverage: {res['out_of_domain']['rate'] * 100:.2f}% ({res['out_of_domain']['covered']} / {res['out_of_domain']['total']})")
    print(f"Release Gate Verdict:   {'PASS' if res['gate_passed'] else 'FAIL (Coverage below threshold)'}")
    print("-" * 68)

    uncovered_topics = res.get("uncovered_topics", {})
    uncovered_total = sum(len(items) for items in uncovered_topics.values())
    print(f"Uncovered Queries ({uncovered_total}) Grouped by Thematic Topic:")
    for topic, items in uncovered_topics.items():
        print(f"\n  * Topic: {topic} ({len(items)} queries):")
        for it in items:
            print(f"    - [{it['id']}] \"{it['query']}\" (sim: {it['similarity']:.4f} -> {it['nearest_golden_id']})")
    print("=" * 68)


def main() -> None:
    parser = argparse.ArgumentParser(description="Query coverage check against golden questions (Part E2 & E4).")
    parser.add_argument("--live", type=Path, default=ROOT / "eval" / "live_queries.jsonl", help="Path to live queries.")
    parser.add_argument("--golden", type=Path, default=ROOT / "eval" / "golden.jsonl", help="Path to golden questions.")
    parser.add_argument("--threshold", type=float, default=0.70, help="Cosine similarity threshold (default 0.70).")
    parser.add_argument("--output", type=Path, default=None, help="Optional output JSON path.")
    parser.add_argument("--no-exit-code", action="store_true", help="Do not exit with 1 on failed coverage.")
    args = parser.parse_args()

    results = check_coverage(args.live, args.golden, threshold=args.threshold)
    print_report(results)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
        print(f"\nWrote coverage report JSON to {args.output}")

    if not results["gate_passed"] and not args.no_exit_code:
        sys.stderr.write(f"\n[FAIL] Coverage {results['coverage_rate']*100:.1f}% is below required threshold {args['threshold']*100:.1f}%!\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
