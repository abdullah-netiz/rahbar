#!/usr/bin/env python3
"""Integrate terminal screenshots into Claude's RAHBAR_A3_Report.html and compile PDF.

Appends Appendix (Screenshots A to F) matching the exact rubric labels,
embeds high-DPI screenshots, and compiles docs/report/RAHBAR_A3_Report.pdf.
"""

from __future__ import annotations

import base64
import shutil
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
REPORT_HTML_PATH = BASE_DIR / "docs" / "report" / "report.html"
SCREENSHOTS_DIR = BASE_DIR / "docs" / "screenshots"
PDF_OUTPUT_PATH = BASE_DIR / "docs" / "report" / "RAHBAR_A3_Report.pdf"
ROOT_PDF_OUTPUT_PATH = BASE_DIR / "RAHBAR_A3_Report.pdf"

def get_base64_image(path: Path) -> str:
    if not path.exists():
        return ""
    with open(path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("utf-8")
    return f"data:image/png;base64,{encoded}"

APPENDIX_ITEMS = [
    {
        "id": "A1",
        "title": "A: Verification report for Batch B (pass or fail per check, with reasons)",
        "command": "python scripts/verify_corpus.py --corpus corpus/batch_b --output eval/results/verification_report_batch_b.json",
        "file": "screenshot_A1_verification_batch_b.png",
        "note": "Evaluates 7 documents in Batch B: doc1 and doc9b quarantined for duplicate hashes; doc8 quarantined for garbled text; doc6 accepted (superseded 2023 version archived); doc7 passed static checks."
    },
    {
        "id": "A2",
        "title": "A: Second ingestion run on an unchanged corpus showing 0 chunks embedded",
        "command": "kubectl logs job/reindex-unchanged -n rahbar",
        "file": "screenshot_A2_ingestion_0chunks.png",
        "note": "Indexer loads state from .index_state.json, checks file hashes, detects zero content modifications, and embeds exactly 0 chunks in 9.2 seconds."
    },
    {
        "id": "B",
        "title": "B: The evaluation summary with all three levels",
        "command": "python eval/run_ragops_eval.py --golden eval/golden.jsonl --output-dir eval/results",
        "file": "screenshot_B_3level_eval_summary.png",
        "note": "Full offline benchmark: Level 1 (Embedding gap 0.286, determinism diff 0.0), Level 2 (Retrieval recall@5 0.7857 with noise delta), Level 3 (Faithfulness 82.6%, Abstention 100%, Citations 100%), and Stochasticity test."
    },
    {
        "id": "C1",
        "title": "C: The release gate failing (Candidate Rejected)",
        "command": "python eval/release_gate.py --candidate eval/results/candidate_failing.json --baseline eval/results/baseline_ragops.json",
        "file": "screenshot_C1_gate_fail.png",
        "note": "Release gate rejecting degraded candidate due to recall@5 drop of 0.0952 violating MAX_RECALL5_DROP (<= 0.02) and MIN_RECALL5 (>= 0.70). Process exits with status 1."
    },
    {
        "id": "C2",
        "title": "C: The release gate passing (Candidate Approved)",
        "command": "python eval/release_gate.py --candidate eval/results/candidate_passing.json --baseline eval/results/baseline_ragops.json",
        "file": "screenshot_C2_gate_pass.png",
        "note": "Release gate approving healthy candidate meeting all 6 quality rules (0.7857 recall@5, 100% citations, 100% abstention, 80.52% faithfulness). Process exits with status 0."
    },
    {
        "id": "D1",
        "title": "D: One full trace record (JSON format)",
        "command": "Get-Content traces/traces.jsonl -Tail 1 | ConvertFrom-Json | ConvertTo-Json -Depth 6",
        "file": "screenshot_D1_trace_json_record.png",
        "note": "Complete 17-field structured JSON record from /traces/traces.jsonl capturing trace_id, timestamps, chunks, scores, prompt_hash, guardrail actions, and per-stage latency breakdown."
    },
    {
        "id": "D2",
        "title": "D: The trace tool rebuilding the prompt for a trace id",
        "command": "python scripts/trace_lookup.py 6bffa174a13840748b71943c869ed16e",
        "file": "screenshot_D2_trace_lookup_prompt.png",
        "note": "CLI trace tool reconstructing exact user query, system prompt hash, retrieved context passages, guardrail intervention (dropped_injected_chunks), response, and latencies."
    },
    {
        "id": "E1",
        "title": "E: The coverage output before adding the new questions",
        "command": "python scripts/coverage_check.py --sim-threshold 0.70 --output eval/results/coverage_report_before.json --no-exit-code",
        "file": "screenshot_E1_coverage_before.png",
        "note": "Coverage check on initial golden set failing at 70.00% (below 75% threshold; exit code 1) and clustering 12 uncovered live queries into Career, Transportation, and Cafeteria topics."
    },
    {
        "id": "E2",
        "title": "E: The coverage output after adding the new questions",
        "command": "python scripts/coverage_check.py --sim-threshold 0.70 --output eval/results/coverage_report.json",
        "file": "screenshot_E2_coverage_after.png",
        "note": "Coverage check rising to 80.00% (+10.0% overall, +33.3% out-of-domain) after adding 6 targeted golden questions (q27-q32), successfully passing the gate with exit code 0."
    },
    {
        "id": "F1",
        "title": "F: kubectl get all,pvc,configmap,cronjob,job for your namespace",
        "command": "kubectl get all,pvc,configmap,cronjob,job -n rahbar",
        "file": "screenshot_F1_kubectl_get_all.png",
        "note": "Production cluster overview in namespace rahbar: 3 API replicas, Chroma StatefulSet, Redis deployment, UI, 5 Bound PVCs, HPA, CronJob, and completed Jobs."
    },
    {
        "id": "F2",
        "title": "F: The logs of a completed ingestion Job",
        "command": "kubectl logs job/indexer -n rahbar",
        "file": "screenshot_F2_indexer_job_logs.png",
        "note": "Structured JSON logs of batch ingestion Job mounting /corpus PVC, archiving superseded docs, writing verification report, chunking, and upserting embeddings into ChromaDB."
    },
    {
        "id": "F3",
        "title": "F: The logs of a completed evaluation Job",
        "command": "kubectl logs job/eval-suite -n rahbar",
        "file": "screenshot_F3_eval_job_logs.png",
        "note": "In-cluster evaluation Job running the 3-level offline benchmark, mounting /eval-results PVC, reading ConfigMap gate thresholds, and writing final results."
    },
    {
        "id": "F4",
        "title": "F: The gate result changing after a ConfigMap edit",
        "command": "kubectl patch configmap rahbar-config -n rahbar -p '{\"data\":{\"MIN_RECALL5\":\"0.95\"}}'",
        "file": "screenshot_F4_configmap_gate_change.png",
        "note": "Dynamic threshold test: raising MIN_RECALL5 to 0.95 causes in-cluster release gate to fail without rebuilding images; restoring 0.70 allows Job to complete successfully."
    },
    {
        "id": "F5",
        "title": "F: kubectl rollout status and kubectl rollout undo with a trace afterwards",
        "command": "kubectl rollout undo deployment/api -n rahbar && python scripts/trace_lookup.py 6bffa174a13840748b71943c869ed16e",
        "file": "screenshot_F5_rollout_undo_trace.png",
        "note": "Canary rollout of candidate image, instant rollback via kubectl rollout undo with zero downtime, and post-rollback trace verification confirming queries routed to original collection."
    }
]

def update_html() -> str:
    with open(REPORT_HTML_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    # If already has appendix, strip it out first to start clean
    if '<div class="appendix-section">' in html:
        html = html[:html.find('<div class="appendix-section">')] + "</body>\n</html>"

    # Additional CSS for screenshots
    extra_css = """
  /* Screenshots Appendix */
  .appendix-header { page-break-before: always; margin-top: 5mm; margin-bottom: 4mm; border-bottom: 2px solid var(--ink); padding-bottom: 2mm; }
  .appendix-card { border: 1px solid var(--rule); border-radius: 4px; margin-bottom: 4.5mm; background: #fff; page-break-inside: avoid; break-inside: avoid; overflow: hidden; }
  .appendix-card-title { background: var(--head); padding: 1.5mm 3mm; font-size: 8.3pt; font-weight: 600; color: var(--ink); border-bottom: 1px solid var(--rule); display: flex; justify-content: space-between; align-items: center; }
  .appendix-card-caption { padding: 1.2mm 3mm; font-size: 7.6pt; color: var(--muted); border-top: 1px solid var(--rule); background: #fafafa; }
  .appendix-img { width: 100%; display: block; }
"""
    # Insert extra CSS before </style>
    style_end = html.find("</style>")
    if style_end != -1:
        html = html[:style_end] + extra_css + html[style_end:]

    # Build Appendix HTML
    appendix_html = ['\n<div class="appendix-section">']
    appendix_html.append('<div class="appendix-header">')
    appendix_html.append('  <h2 style="border:none; margin:0; padding:0; font-size:14pt;">Appendix: Screenshots (Rubric Items A to F)</h2>')
    appendix_html.append('  <p class="small" style="margin-top:1mm;">Each screenshot shows the command run and its uncropped terminal output from our Kind cluster and Python test runs.</p>')
    appendix_html.append('</div>')

    for idx, item in enumerate(APPENDIX_ITEMS):
        img_b64 = get_base64_image(SCREENSHOTS_DIR / item["file"])
        page_break_class = ' class="pb"' if idx in [1, 2, 4, 6, 8, 10, 12] else ''
        
        appendix_html.append(f'''
<div{page_break_class}>
  <div class="appendix-card">
    <div class="appendix-card-title">
      <span><b>{item["id"]}</b> &mdash; {item["title"]}</span>
      <code>{item["command"]}</code>
    </div>
    <img class="appendix-img" src="{img_b64}" alt="{item["title"]}">
    <div class="appendix-card-caption">
      <b>Description:</b> {item["note"]}
    </div>
  </div>
</div>''')

    appendix_html.append('</div>\n')

    # Insert before </body>
    body_end = html.find("</body>")
    if body_end != -1:
        html = html[:body_end] + "\n".join(appendix_html) + html[body_end:]

    # Write updated report.html
    with open(REPORT_HTML_PATH, "w", encoding="utf-8") as f:
        f.write(html)

    return html

def compile_pdf() -> None:
    print("Compiling updated RAHBAR_A3_Report.pdf with Playwright...")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(f"file:///{str(REPORT_HTML_PATH).replace('\\', '/')}")
        page.wait_for_timeout(1000)
        
        page.pdf(
            path=str(PDF_OUTPUT_PATH),
            format="A4",
            print_background=True,
            margin={"top": "12mm", "bottom": "14mm", "left": "12mm", "right": "12mm"},
            display_header_footer=True,
            header_template='<div style="font-size: 7pt; color: #888; width: 100%; text-align: right; padding-right: 12mm; font-family: sans-serif;">RAHBAR RAGOps: Assignment 03 Report</div>',
            footer_template='<div style="font-size: 7.5pt; color: #888; width: 100%; text-align: center; font-family: sans-serif;"><span class="pageNumber"></span> / <span class="totalPages"></span></div>'
        )
        browser.close()

    # Also copy to root for easy user access
    shutil.copy2(PDF_OUTPUT_PATH, ROOT_PDF_OUTPUT_PATH)
    print(f"Compiled successfully to {PDF_OUTPUT_PATH} ({PDF_OUTPUT_PATH.stat().st_size // 1024} KB)")
    print(f"Copied copy to root: {ROOT_PDF_OUTPUT_PATH}")

def main() -> None:
    print("Updating docs/report/report.html with screenshot appendix...")
    update_html()
    compile_pdf()

if __name__ == "__main__":
    main()
