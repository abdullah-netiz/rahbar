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

```bash
# D2. Look up a specific trace record by trace ID (or prefix)
python scripts/trace_lookup.py tr-001-attendance

# D2. Stream live cluster logs and filter by trace ID
kubectl logs deployment/api -n rahbar | python scripts/trace_lookup.py tr-001-attendance --stdin

# D3. Compute observability metrics and stage latency summary (rolling 1-hour window)
python scripts/trace_summary.py --window 3600 --output eval/results/trace_summary.json

# D3. Summarize all historical query traces across the entire dataset
python scripts/trace_summary.py
```

### Part E: Drift and Coverage Checking

```bash
# E2. Run live query coverage verification (Before gap closing - Decision: FAIL)
python scripts/coverage_check.py --threshold 0.70 --output eval/results/coverage_report_before.json --no-exit-code

# E3. Run full evaluation suite after ingesting Batch B (data drift assessment)
python eval/run_ragops_eval.py --golden eval/golden.jsonl --output-dir eval/results

# E4. Run live query coverage verification after gap closing (Decision: PASS)
python scripts/coverage_check.py --threshold 0.70 --output eval/results/coverage_report.json
```

### Part F: Run It on Kubernetes (RAGOps Cluster Operations)

```bash
# F1. Deploy full stack with persistent volume claims (traces, corpus, eval-results)
kubectl apply -k k8s/base

# F2. Run the offline evaluation suite as an in-cluster Kubernetes Job
kubectl apply -f k8s/base/eval-job.yaml
kubectl wait --for=condition=complete job/eval-suite -n rahbar --timeout=120s
kubectl logs job/eval-suite -n rahbar

# F2. Dynamically modify release gate thresholds via ConfigMap (without image rebuild)
kubectl patch configmap rahbar-config -n rahbar --type merge -p '{"data":{"MIN_RECALL5":"0.95"}}'
kubectl delete job eval-suite -n rahbar
kubectl apply -f k8s/base/eval-job.yaml   # Observe release gate FAIL in logs

# F3. Deploy candidate release with isolated collection
kubectl apply -f k8s/base/api-candidate-deployment.yaml

# F3. Zero-downtime rolling update to live production deployment
kubectl set image deployment/api api=rahbar-api:candidate -n rahbar
kubectl rollout status deployment/api -n rahbar

# F3. Roll back bad release and verify previous collection in traces
kubectl rollout undo deployment/api -n rahbar
kubectl rollout status deployment/api -n rahbar
python scripts/trace_lookup.py <trace_id>
```

---

## Submission & Deliverables

- **Active Pull Request**: [PR #1 (dev -> main)](https://github.com/abdullah-netiz/rahbar/pull/1)
- **Submission Dossier & Compliance Matrix**: See [`docs/SUBMISSION.md`](docs/SUBMISSION.md) for full Google Classroom deliverables, live CI/CD links, and rubric compliance tables.
- **Evaluation Benchmark**: Golden dataset evaluation results in [`eval/results.json`](eval/results.json) compared against [`eval/baseline.json`](eval/baseline.json).
- **Architecture Decision Records**: Four ADRs documented under [`docs/adr/`](docs/adr/).
- **Failure Analysis**: Comprehensive analysis across 6 stages in [`docs/FAILURE-ANALYSIS.md`](docs/FAILURE-ANALYSIS.md).
- **Cluster Evidence**: Live cluster outputs and branch protection records in [`docs/evidence/`](docs/evidence/).
