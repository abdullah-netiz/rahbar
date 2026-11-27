# RAHBAR Kubernetes Architecture & RAGOps Manifests (Part F)

This directory contains the production Kubernetes manifests for deploying the RAHBAR grounded RAG system and running RAGOps lifecycle operations.

---

## Directory Structure

```
k8s/
â”œâ”€â”€ base/
â”‚   â”œâ”€â”€ namespace.yaml                   # rahbar dedicated namespace
â”‚   â”œâ”€â”€ configmap.yaml                   # Runtime settings & dynamic release gate thresholds
â”‚   â”œâ”€â”€ secret.placeholder.yaml          # Gitignored secret template for LLM API keys
â”‚   â”œâ”€â”€ traces-pvc.yaml                  # 1Gi PVC mounted at /traces for persistent trace logging
â”‚   â”œâ”€â”€ corpus-pvc.yaml                  # 1Gi PVC mounted at /corpus for data lake, quarantine, & archive
â”‚   â”œâ”€â”€ eval-results-pvc.yaml            # 1Gi PVC mounted at /eval-results for eval benchmarks & reports
â”‚   â”œâ”€â”€ services.yaml                    # ClusterIP services for API, Chroma, Redis, and UI
â”‚   â”œâ”€â”€ chroma-statefulset.yaml          # Chroma vector store with volumeClaimTemplates (Reader/Writer isolation)
â”‚   â”œâ”€â”€ redis.yaml                       # Semantic query cache with persistent storage
â”‚   â”œâ”€â”€ api-deployment.yaml              # Production API (3 replicas, maxUnavailable: 0, probes)
â”‚   â”œâ”€â”€ api-candidate-deployment.yaml    # Candidate API (isolated collection, candidate image)
â”‚   â”œâ”€â”€ ui-deployment.yaml               # Web frontend chat interface
â”‚   â”œâ”€â”€ indexer-job.yaml                 # Batch ingestion & verification Job (sole writer to Chroma)
â”‚   â”œâ”€â”€ reindex-cronjob.yaml             # Scheduled weekly re-indexing CronJob
â”‚   â”œâ”€â”€ eval-job.yaml                    # Three-level evaluation suite Job with dynamic release gate enforcement
â”‚   â”œâ”€â”€ ingress.yaml                     # NGINX Ingress rules (/ to UI, /api to API)
â”‚   â”œâ”€â”€ hpa.yaml                         # HorizontalPodAutoscaler (CPU 70%, 3 to 8 replicas)
â”‚   â”œâ”€â”€ networkpolicy.yaml               # Deny-by-default egress & ingress security policies
â”‚   â””â”€â”€ kustomization.yaml               # Base Kustomize bundle
â”œâ”€â”€ overlays/
â”‚   â”œâ”€â”€ dev/                             # Local development overlay (local image tags)
â”‚   â””â”€â”€ prod/                            # Production registry overlay
â””â”€â”€ eval-job.yaml                        # Standalone copy for direct kubectl apply
```

---

## 1. Storage & Persistence (F1)

| PVC Name | Size | Mount Path | Purpose |
|---|---|---|---|
| `traces-pvc` | 1Gi | `/traces` in API | Stores `traces.jsonl` query traces so observability persists across pod restarts |
| `corpus-pvc` | 1Gi | `/corpus` in Indexer | Persists raw data lake, `/corpus/quarantine/` problem docs, and archived document versions |
| `eval-results-pvc` | 1Gi | `/eval-results` in Eval Job | Stores evaluation reports, benchmark JSONs, and release gate decisions |
| `chroma-data` | 1Gi | `/chroma/chroma` in Chroma | Vector store index data (backed by StatefulSet `volumeClaimTemplates`) |
| `redis-data` | 1Gi | `/data` in Redis | Semantic cache append-only file persistence |

---

## 2. In-Cluster Evaluation Job & Dynamic Release Gate (F2)

The offline 3-level evaluation suite (`eval/run_ragops_eval.py`) runs inside the cluster as a batch Job:

```bash
# Submit evaluation Job
kubectl apply -f k8s/base/eval-job.yaml

# Wait for completion and inspect execution logs
kubectl wait --for=condition=complete job/eval-suite -n rahbar --timeout=120s
kubectl logs job/eval-suite -n rahbar
```

### Dynamic Threshold Control via ConfigMap
The release gate reads thresholds directly from `rahbar-config` ConfigMap keys:
- `MAX_RECALL5_DROP`: maximum allowable drop in recall@5 against baseline (e.g. `0.02`)
- `MIN_RECALL5`: absolute floor for retrieval recall@5 (e.g. `0.70`)
- `MIN_CITATION_VALIDITY`: citation grounding floor (e.g. `0.95`)
- `MIN_ABSTENTION`: unanswerable question refusal floor (e.g. `0.15`)
- `MAX_P95_LATENCY_MS`: latency SLA ceiling (e.g. `150.0`)

Modifying any threshold via `kubectl edit configmap rahbar-config -n rahbar` instantly alters release gate decisions on subsequent Job runs **without rebuilding container images**.

---

## 3. Controlled Release Workflow (F3)

### Step 1: Deploy Candidate Deployment
Deploy the candidate pipeline alongside production with an isolated collection (`rahbar-candidate`):
```bash
kubectl apply -f k8s/base/api-candidate-deployment.yaml
```

### Step 2: Validate with In-Cluster Eval Job
Run the evaluation Job against the candidate. If gate thresholds are violated, the Job exits with status `1`, blocking the release.

### Step 3: Zero-Downtime Rolling Update
If the gate passes, rollout the new image to the live production Deployment:
```bash
kubectl set image deployment/api api=rahbar-api:candidate -n rahbar
kubectl rollout status deployment/api -n rahbar
```
`maxUnavailable: 0` ensures existing pods continue serving live traffic until new pods pass `/readyz` probes.

### Step 4: Instant Rollback on Degradation
If live performance degrades or unintended drift occurs:
```bash
kubectl rollout undo deployment/api -n rahbar
kubectl rollout status deployment/api -n rahbar
```
After rollback, inspect query traces via `scripts/trace_lookup.py` to verify queries are safely routed to the restored collection.
