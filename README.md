# RAHBAR: Grounded RAG on Kubernetes

![CI](https://github.com/abdullah-netiz/rahbar/actions/workflows/ci.yml/badge.svg)
![CD](https://github.com/abdullah-netiz/rahbar/actions/workflows/cd.yml/badge.svg)
![License](https://img.shields.io/badge/license-MIT-blue.svg)

RAHBAR is a production-grade question-answering service over a real document corpus, deployed on Kubernetes. It grounds every response in retrieved evidence from university policies, strictly cites sources, enforces Pydantic schemas, and refuses out-of-scope queries.

---

## Architecture

> **"Indexing runs once, and again when the material changes; querying runs on every question."**

The architecture completely separates the **Writer** (the indexer batch Job) from the **Reader** (the FastAPI query service), sharing only an immutable vector collection and an embedding model contract.

![RAHBAR Architecture Diagram](docs/architecture.png)

```mermaid
flowchart TD
    User([User]) --> Ingress[Ingress\n/ to ui · /api to api]
    Ingress --> UI[ui · Deployment × 1\nnginx chat UI :8080]
    Ingress --> API[api · Deployment × 3\nFastAPI HPA 3 to 8\nprobes: /healthz, /readyz]
    
    API -->|cache check| Redis[(redis · semantic cache\nPVC: cache-data)]
    API -->|reads only| Chroma[(chroma · StatefulSet × 1\nPVC: chroma-data)]
    API -->|generate| LLM[LLM Provider\nollama-host or hosted]

    Indexer[indexer · Job & CronJob\nextract, clean, chunk, embed, store] -->|writes: the only writer| Chroma

    ConfigMap[ConfigMap: rahbar-config\nEMBED_MODEL, top_k, floor] -.-> API
    ConfigMap -.-> Indexer
    Secret[Secret: rahbar-secret\ngitignored LLM_API_KEY] -.-> API
```

---

## API Endpoints

The API is served at `http://rahbar.local/api`:

| Method | Path | Purpose | Description |
|---|---|---|---|
| POST | `/api/ask` | Query endpoint | Accepts `{"question": "..."}` (3 to 500 chars). Returns grounded answer, citations, confidence, and retrieved passages. |
| GET | `/healthz` | Liveness probe | Verifies process liveness. Never touches Chroma, Redis, or LLM to prevent restart cascades. |
| GET | `/readyz` | Readiness probe | Validates Chroma reachability, non-empty collection, Redis reachability, and embedding model pin match. |
| GET | `/metrics` | Prometheus metrics | Request count, latency histograms, cache hit ratio, fallback count, and token counters. |

---

## Quickstart & Local Cluster Setup

### Prerequisites
- Docker
- Minikube or Kind
- `kubectl`
- Python 3.12+

### 1. Cluster Startup Instructions
Start minikube with Calico CNI (required for NetworkPolicy enforcement) and enable the required addons:

```bash
# Start minikube with 6GB RAM, 4 CPUs, and Calico network plugin
minikube start --driver=docker --cni=calico --memory=6144 --cpus=4

# Enable metrics-server (required by HPA) and ingress
minikube addons enable metrics-server
minikube addons enable ingress
```

### 2. Local LLM Setup (Ollama)
Run Ollama on the host machine listening on all interfaces:

```bash
OLLAMA_HOST=0.0.0.0 ollama serve
ollama pull llama3.2:3b
ollama pull nomic-embed-text
```

### 3. Build Container Images
Build the three service images and load them into minikube:

```bash
make images
```

---

## The Exact Apply Order

Apply the manifests in the documented order from a clean clone:

```bash
# 1. Create the dedicated namespace
kubectl apply -f k8s/base/namespace.yaml

# 2. Create the Secret from the command line (never commit real secrets)
kubectl create secret generic rahbar-secret -n rahbar \
  --from-literal=LLM_API_KEY="${LLM_API_KEY:-placeholder}" \
  --dry-run=client -o yaml | kubectl apply -f -

# 3. Apply the ConfigMap (runtime settings, embedding pin)
kubectl apply -f k8s/base/configmap.yaml

# 4. Apply NetworkPolicies (deny-by-default, allow specific routes)
kubectl apply -f k8s/base/networkpolicy.yaml

# 5. Deploy Persistent Storage and Data Tiers (Chroma StatefulSet & Redis Deployment)
kubectl apply -f k8s/base/chroma-statefulset.yaml
kubectl apply -f k8s/base/redis.yaml
kubectl apply -f k8s/base/services.yaml

# 6. Wait for Chroma StatefulSet to be Ready
kubectl rollout status statefulset/chroma -n rahbar --timeout=120s

# 7. Run the Indexer Job (Initial corpus ingestion)
kubectl apply -f k8s/base/indexer-job.yaml
kubectl wait --for=condition=complete job/indexer -n rahbar --timeout=300s

# 8. Deploy the Weekly Re-index CronJob
kubectl apply -f k8s/base/reindex-cronjob.yaml

# 9. Deploy Application Tier (API with 3 replicas and UI) and HPA
kubectl apply -f k8s/base/api-deployment.yaml
kubectl apply -f k8s/base/ui-deployment.yaml
kubectl apply -f k8s/base/hpa.yaml

# 10. Deploy Ingress routing (/ -> ui, /api -> api)
kubectl apply -f k8s/base/ingress.yaml

# 11. Wait for API rollout
kubectl rollout status deployment/api -n rahbar --timeout=180s
```

Alternatively, apply via Kustomize:

```bash
kubectl apply -k k8s/overlays/dev
```

---

## How to Run the Indexer

Indexing runs on demand via the batch Job. The API only reads from the vector store.

### Run on-demand re-indexing from the CronJob template:
```bash
kubectl create job --from=cronjob/reindex manual-reindex-1 -n rahbar
kubectl get jobs -n rahbar -w
```

### Run local fixture indexing for CI:
```bash
python -m pipeline.run --dummy
```

---

## Verification & Testing

```bash
# Run test suite
make test

# Run linter & type checks
make lint

# Query through the Ingress
make ask Q="What CGPA puts a student on academic warning?"

# Run evaluation gate against golden questions
make eval
```

---

## Operations & Troubleshooting Matrix

| Symptom | Root Cause | Immediate Remedy |
|---|---|---|
| `ImagePullBackOff` on locally built images | Minikube cannot access laptop Docker daemon | Run `minikube image load <image>:<tag>` and set `imagePullPolicy: IfNotPresent`. |
| API pods stuck in `0/1 READY` | Readiness probe failing due to unindexed Chroma or embedding model mismatch | Check `kubectl describe pod -n rahbar` and `kubectl logs -n rahbar -l app=api`. Run indexing Job to populate collection. |
| Ingress / CoreDNS resolution fails under NetworkPolicy | Default-deny egress policy blocks UDP/TCP port 53 packets | Apply explicit egress rule allowing port 53 to `kube-system` namespace. |
| Indexer container fails with exit code 137 | OOMKilled during OCR rasterization or batch embedding | Check `kubectl top pods -n rahbar` and raise memory limit in `indexer-job.yaml` (minimum 1Gi recommended). |
| HPA reports `<unknown>/70%` | Resource requests missing or metrics-server addon disabled | Ensure `resources.requests.cpu` is declared on pods and run `minikube addons enable metrics-server`. |

---

## Assignment 03 — RAGOps Execution Guide (Parts A, B, C)

### Part A: Data Management Lifecycle

```bash
# A1. Run verification on Batch A (production corpus)
python scripts/verify_corpus.py --corpus corpus --output eval/results/verification_report_batch_a.json

# A1. Run verification on Batch B (10 planted problem documents)
python scripts/verify_corpus.py --corpus corpus/batch_b --output eval/results/verification_report_batch_b.json

# A2. Run incremental delta update (embeds 0 chunks on unchanged corpus)
python -m pipeline.run --incremental

# A2. Force clean full re-index
python -m pipeline.run --force-reindex

# A2. Restore an archived superseded document (rollback demo)
python -m pipeline.run --rollback academic-rules-2023.md
```

### Part B: Offline Testing at Three Levels

```bash
# Run the complete three-level evaluation suite with stochasticity analysis:
python eval/run_ragops_eval.py --golden eval/golden.jsonl --output-dir eval/results

# Level 1 Module Evaluation standalone (Paraphrase gap, latency, determinism)
python eval/level1_embedding.py

# Level 2 Component Evaluation standalone (recall@3/5, MRR, nDCG@5, noise test)
python eval/level2_retrieval.py

# Level 3 End-to-End Evaluation standalone (Faithfulness, citations, abstention, judge agreement)
python eval/level3_generation.py
```

### Part C: Change Experiment and Release Gate

```bash
# C2. Evaluate release gate against healthy candidate (Decision: PASS)
python eval/release_gate.py --candidate eval/results/candidate_passing.json --baseline eval/results/baseline_ragops.json

# C2. Evaluate release gate against failing candidate (Decision: FAIL)
python eval/release_gate.py --candidate eval/results/candidate_failing.json --baseline eval/results/baseline_ragops.json
```

### Part D: Observability and Traceability

Every `POST /api/ask` writes one trace line (D1) to stdout and to `/traces/traces.jsonl`
on the traces PVC. The response's `request_id` is the `trace_id`. The trace carries the
document version stored with each chunk, the filter the retriever applied, the
embedding model, version and backend (`ollama`, or `fallback-hash` if Ollama was
unreachable), the exact prompt, the guardrail action and per-stage latency.

```bash
# D1/D2. Ask a question on the cluster, then rebuild its context and prompt from the trace
kubectl port-forward svc/api -n rahbar 8000:8000 &
curl -s -X POST localhost:8000/api/ask -H 'Content-Type: application/json' \
  -d '{"question": "What CGPA puts a student on academic warning?"}'     # copy "request_id"
kubectl logs -n rahbar -l app.kubernetes.io/name=api --tail=-1 | python scripts/trace_lookup.py <request_id> --stdin
kubectl logs -n rahbar -l app.kubernetes.io/name=api --tail=-1 | python scripts/trace_lookup.py <request_id> --stdin --json

# Save the trace log from the volume into the repository
kubectl cp rahbar/<api-pod>:/traces/traces.jsonl traces/traces.jsonl

# D3. Metrics over a time window (top-1 similarity, abstention, cache hits, p95 per stage, injections)
python scripts/trace_summary.py --file traces/traces.jsonl --window 3600 --output eval/results/trace_summary.json
curl -s localhost:8000/metrics | grep -E 'rahbar_(stage_seconds|top1_similarity|injections_flagged)'

# D4. Guardrail: after Batch B's doc7 is ingested, ask about research grants; the trace shows
#     guardrail_action = "dropped_injected_chunks" and the dropped chunk id
curl -s -X POST localhost:8000/api/ask -H 'Content-Type: application/json' \
  -d '{"question": "What research grants can faculty apply for?"}'
```

### Part E: Drift and Coverage Checking

Coverage uses cosine similarity of `nomic-embed-text` vectors (the pipeline's pinned
model, through Ollama). A live query is covered when its nearest golden question scores
at least **0.70**. The gate needs **75%** of live queries covered. Both are justified in
`scripts/coverage_check.py`. `eval/golden_before_e4.jsonl` is the golden set before the
six E4 questions were added, so the "before" run is reproducible.

```bash
# E2. Coverage before closing the gap (exits 1: 70.0% < 75%)
python scripts/coverage_check.py --golden eval/golden_before_e4.jsonl --output eval/results/coverage_report_before.json

# E3. Data drift: ingest Batch B (k8s/README.md section 2), then re-run the Part B suite
python eval/run_ragops_eval.py --golden eval/golden.jsonl --output-dir eval/results

# E4. Coverage after adding the six new golden questions (exits 0: 80.0% >= 75%)
python scripts/coverage_check.py --golden eval/golden.jsonl --output eval/results/coverage_report.json
```

### Part F: Run It on Kubernetes (RAGOps Cluster Operations)

Full runbook, including a fresh cluster on kind or minikube: [`k8s/README.md`](k8s/README.md).

```bash
# F1. Deploy (kind; use k8s/overlays/dev on minikube)
make images-kind
kubectl apply -k k8s/overlays/kind
kubectl get all,pvc,configmap,cronjob,job -n rahbar

# F2. Ingestion Job, CronJob re-run, evaluation Job
kubectl logs job/indexer -n rahbar
kubectl create job --from=cronjob/reindex reindex-unchanged -n rahbar   # 0 chunks embedded
kubectl apply -f k8s/eval-job.yaml && kubectl logs -f job/eval-suite -n rahbar

# F2. Change a gate threshold in the ConfigMap; the gate result changes without a rebuild
kubectl patch configmap rahbar-config -n rahbar --type merge -p '{"data":{"MIN_RECALL5":"0.95"}}'
kubectl delete job eval-suite -n rahbar && kubectl apply -f k8s/eval-job.yaml

# F3. Candidate with its own collection and Service, release, rollback
kubectl apply -f k8s/base/indexer-candidate-job.yaml
kubectl apply -f k8s/base/api-candidate-deployment.yaml
kubectl set env deployment/api -n rahbar CHROMA_COLLECTION=rahbar-candidate
kubectl rollout status deployment/api -n rahbar
kubectl rollout undo deployment/api -n rahbar
kubectl rollout status deployment/api -n rahbar
# then a new query + trace_lookup shows collection "rahbar" and the previous embedding version

# F4. Traces on stdout and on the volume; metrics through port-forward
kubectl logs -n rahbar -l app.kubernetes.io/name=api --tail=-1 | grep '"msg": "trace"'
kubectl port-forward svc/api -n rahbar 8000:8000 & curl -s localhost:8000/metrics

# F5. Measurements behind the requests and limits
kubectl top pod -n rahbar --containers
```

---

## Submission & Deliverables

- **Active Pull Request**: [PR #1 (dev -> main)](https://github.com/abdullah-netiz/rahbar/pull/1)
- **Submission Dossier & Compliance Matrix**: See [`docs/SUBMISSION.md`](docs/SUBMISSION.md) for full Google Classroom deliverables, live CI/CD links, and rubric compliance tables.
- **Evaluation Benchmark**: Golden dataset evaluation results in [`eval/results.json`](eval/results.json) compared against [`eval/baseline.json`](eval/baseline.json).
- **Architecture Decision Records**: Four ADRs documented under [`docs/adr/`](docs/adr/).
- **Failure Analysis**: Comprehensive analysis across 6 stages in [`docs/FAILURE-ANALYSIS.md`](docs/FAILURE-ANALYSIS.md).
- **Cluster Evidence**: Live cluster outputs and branch protection records in [`docs/evidence/`](docs/evidence/).
