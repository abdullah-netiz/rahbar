# Screenshots for the report appendix

Each screenshot must show the command and its full output in the terminal, uncropped,
labelled with its part and item. Every command below was run on the kind cluster on
28 Nov 2026; the file next to it holds the output of that run, so you know what to expect.

Run from the `rahbar/` folder in Git Bash. First:

```bash
export MSYS_NO_PATHCONV=1          # stops Git Bash rewriting /paths in kubectl arguments
export PYTHONIOENCODING=utf-8
kubectl port-forward svc/api -n rahbar 8000:8000 &   # for the curl commands
```

| Label | Command | Captured output |
|---|---|---|
| **A1** verification report for Batch B | `kubectl logs job/ingest-batch-b -n rahbar \| grep -E "quarantined\|verification report"` and `python scripts/verify_corpus.py --corpus corpus/batch_b --output eval/results/verification_report_batch_b.json` | `A_E3_ingest_batch_b_job_logs.txt`, `eval/results/live/verification_report_cluster_after_batch_b.json` |
| **A2** second ingestion, 0 chunks | `kubectl create job --from=cronjob/reindex reindex-shot -n rahbar && kubectl wait --for=condition=complete job/reindex-shot -n rahbar && kubectl logs job/reindex-shot -n rahbar` | `A2_unchanged_rerun_logs.txt` |
| A2 (optional) rollback | `kubectl logs job/rollback-handbook -n rahbar` | `A2_rollback_handbook_logs.txt` |
| **B** evaluation summary, three levels | `kubectl logs job/eval-suite -n rahbar` | `B_eval_job_live_baseline_logs.txt` |
| **C** gate failing | `python eval/release_gate.py --candidate eval/results/candidate_failing.json --baseline eval/results/baseline_ragops.json` | `C_F3_eval_candidate_topk1_FAIL_logs.txt` |
| **C** gate passing | `python eval/release_gate.py --candidate eval/results/candidate_passing.json --baseline eval/results/baseline_ragops.json` | `C_F3_eval_candidate_chunk40_logs.txt` |
| **D1** one full trace record | `curl -s -X POST localhost:8000/api/ask -H 'Content-Type: application/json' -d '{"question":"What research grants can faculty apply for from ORIC?","is_followup":true}'` then `kubectl logs -n rahbar -l app.kubernetes.io/name=api --tail=-1 \| grep <request_id> \| grep '"msg": "trace"'` | `D1_full_trace_record.txt` |
| **D2** trace tool rebuilds the prompt | `kubectl logs -n rahbar -l app.kubernetes.io/name=api --tail=-1 \| python scripts/trace_lookup.py <request_id> --stdin` | `D4_guardrail_doc7_trace_lookup.txt`, `D2_trace_lookup_q24_after_batch_b.txt` |
| D3 (optional) metrics summary | `python scripts/trace_summary.py --file traces/traces.jsonl` | `D3_trace_summary.txt` |
| **E** coverage before | `python scripts/coverage_check.py --golden eval/golden_before_e4.jsonl` | (exit 1, 70.0%) |
| **E** coverage after | `python scripts/coverage_check.py --golden eval/golden.jsonl` | (exit 0, 80.0%) |
| **F** cluster objects | `kubectl get all,pvc,configmap,cronjob,job -n rahbar` | `F1_kubectl_get_all.txt` |
| **F** completed ingestion Job logs | `kubectl logs job/indexer -n rahbar` | `F2_indexer_job_logs.txt` |
| **F** completed evaluation Job logs | `kubectl logs job/eval-suite -n rahbar` | `B_eval_job_live_baseline_logs.txt` |
| **F** gate changes after a ConfigMap edit | `kubectl get cm rahbar-config -n rahbar -o jsonpath='{.data.MIN_RECALL5}'`, the `kubectl patch` line from `k8s/README.md` section 3, then `kubectl logs job/eval-suite-candidate -n rahbar \| tail -15` | `F2_gate_after_configmap_edit_MIN_RECALL5_0.80_logs.txt` (vs `C_F3_eval_candidate_chunk40_logs.txt`) |
| **F** rollout status, rollout undo, trace after | the commands in `k8s/README.md` section 4, steps 3 to 5 | `F3_rollout_release_and_undo.txt` |

Re-running an evaluation Job takes 20 to 45 minutes (CPU-only Ollama), so for the
logs screenshots use `kubectl logs` on the Jobs that already ran. They stay until
deleted. For the ConfigMap screenshot, show the `kubectl patch` command and the
existing log, or re-run `k8s/eval-job-candidate.yaml` if you have the time.
