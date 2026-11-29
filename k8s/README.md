# RAHBAR on Kubernetes: RAGOps manifests (Part F)

Every manifest is in this directory. A fresh cluster reaches a working pipeline with
the commands below, in this order. Namespace: `rahbar`.

## 0. Layout

| File | Object | RAGOps responsibility |
|---|---|---|
| `base/namespace.yaml` | Namespace | isolation of the whole pipeline |
| `base/configmap.yaml` | ConfigMap `rahbar-config` | runtime settings, embedding pin + version, **release-gate thresholds** |
| `base/corpus-pvc.yaml` | PVC `corpus-pvc` | data lake, `quarantine/`, `archive/`, index state (survive restarts) |
| `base/traces-pvc.yaml` | PVC `traces-pvc` | `/traces/traces.jsonl`, the trace log for the report scripts |
| `base/eval-results-pvc.yaml` | PVC `eval-results-pvc` | evaluation result files and gate decisions |
| `base/chroma-statefulset.yaml` | StatefulSet + PVC | vector store |
| `base/services.yaml` | Services | `api`, `chroma`, `redis`, `ui` |
| `base/api-deployment.yaml` | Deployment `api` | live query pipeline; `maxUnavailable: 0` rolling update |
| `base/indexer-job.yaml` | Job `indexer` | ingest + verify + incremental update: **the only writer to Chroma** |
| `base/reindex-cronjob.yaml` | CronJob `reindex` | the same ingestion on a schedule (`concurrencyPolicy: Forbid`) |
| `base/networkpolicy.yaml` | NetworkPolicies | default deny; only indexer pods may reach Chroma besides the read-only APIs |
| `base/indexer-candidate-job.yaml` | Job `indexer-candidate` | builds the candidate collection `rahbar-candidate` (applied explicitly) |
| `base/api-candidate-deployment.yaml` | Deployment + Service `api-candidate-svc` | the candidate pipeline (applied explicitly) |
| `eval-job.yaml` (= `base/eval-job.yaml`) | Job `eval-suite` | Part B suite + release gate; fails the Job when the gate fails |
| `corpus-loader.yaml` | Pod | copy unseen documents onto the data lake; copy results out |
| `overlays/dev`, `overlays/kind`, `overlays/prod` | Kustomize | image tags; `kind` also points Ollama at `host.docker.internal` |

## 1. Fresh cluster

Ollama runs on the host and must have both models:

```bash
OLLAMA_HOST=0.0.0.0 ollama serve
ollama pull llama3.2:3b
ollama pull nomic-embed-text
```

**kind** (what this repository was last run on):

```bash
kind create cluster --name rahbar-cluster
make images-kind                       # builds rahbar-{api,indexer,ui}:dev, loads them into kind
kubectl apply -f k8s/base/namespace.yaml
kubectl create secret generic rahbar-secret -n rahbar \
  --from-literal=LLM_API_KEY="${LLM_API_KEY:-placeholder}" --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -k k8s/overlays/kind
```

**minikube** (same, with the minikube host alias):

```bash
make cluster && make images
kubectl apply -f k8s/base/namespace.yaml
kubectl create secret generic rahbar-secret -n rahbar \
  --from-literal=LLM_API_KEY="${LLM_API_KEY:-placeholder}" --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -k k8s/overlays/dev
```

> On kind, `host.minikube.internal` does not resolve. With the dev overlay every
> embedding silently falls back to the hash vector and every answer to the
> "unable to answer" fallback. Use `overlays/kind`. Traces show it: `embed_backend`
> must be `ollama`, never `fallback-hash`.

Then wait for the pipeline:

```bash
kubectl rollout status statefulset/chroma -n rahbar --timeout=180s
kubectl wait --for=condition=complete job/indexer -n rahbar --timeout=600s
kubectl logs job/indexer -n rahbar
kubectl rollout status deployment/api -n rahbar --timeout=300s
kubectl get all,pvc,configmap,cronjob,job -n rahbar          # screenshot F
```

If the collection was built while Ollama was unreachable, rebuild it once with the
real embeddings: `kubectl create job --from=cronjob/reindex reindex-full -n rahbar`
after deleting `/corpus/.index_state.json` through the loader pod (section 2).

## 2. F1/F2: data lake, ingestion Job, unseen documents

```bash
# Second run on an unchanged corpus: the log must say "embedded exactly 0 chunks"
kubectl create job --from=cronjob/reindex reindex-unchanged -n rahbar
kubectl wait --for=condition=complete job/reindex-unchanged -n rahbar --timeout=300s
kubectl logs job/reindex-unchanged -n rahbar

# Demo: ingest a batch you have not seen
kubectl apply -f k8s/corpus-loader.yaml
kubectl wait --for=condition=Ready pod/corpus-loader -n rahbar --timeout=60s
kubectl cp ./path/to/new_docs/. rahbar/corpus-loader:/corpus/
kubectl create job --from=cronjob/reindex ingest-demo -n rahbar
kubectl wait --for=condition=complete job/ingest-demo -n rahbar --timeout=600s
kubectl logs job/ingest-demo -n rahbar                       # verification + quarantine lines
kubectl exec -n rahbar corpus-loader -- ls -la /corpus/quarantine /corpus/archive

# Survives restarts: delete the pods, the files are still on corpus-pvc
kubectl delete pod corpus-loader -n rahbar
```

## 3. F2: evaluation Job and the ConfigMap gate

```bash
kubectl delete job eval-suite -n rahbar --ignore-not-found
kubectl apply -f k8s/eval-job.yaml
kubectl wait --for=condition=complete job/eval-suite -n rahbar --timeout=600s \
  || kubectl wait --for=condition=failed job/eval-suite -n rahbar --timeout=10s
kubectl logs job/eval-suite -n rahbar                        # summary table + gate verdict
kubectl get job eval-suite -n rahbar                          # Complete = PASS, Failed = gate FAIL
```

The gate's baseline (`eval/results/baseline_ragops.json`) is baked into the API image
by `make sync-eval`. If it is missing the Job exits 2 instead of comparing the
candidate with itself.

Changing a threshold changes the outcome without rebuilding the image:

```bash
kubectl patch configmap rahbar-config -n rahbar --type merge -p '{"data":{"MIN_RECALL5":"0.95"}}'
kubectl delete job eval-suite -n rahbar && kubectl apply -f k8s/eval-job.yaml
kubectl wait --for=condition=failed job/eval-suite -n rahbar --timeout=600s
kubectl logs job/eval-suite -n rahbar | tail -15             # recall@5 rule now FAILs
kubectl patch configmap rahbar-config -n rahbar --type merge -p '{"data":{"MIN_RECALL5":"0.70"}}'
```

Copy the result files out for the repository:

```bash
kubectl apply -f k8s/corpus-loader.yaml
kubectl cp rahbar/corpus-loader:/eval-results/. ./eval/results/cluster/
```

## 4. F3: controlled release and rollback

The candidate differs from the live pipeline by its collection (`rahbar-candidate`,
built with the C1 indexing change) and, if the change is a query-time setting, by an
env var in `api-candidate-deployment.yaml`.

```bash
# 1. Build the candidate collection, then start the candidate API
kubectl apply -f k8s/base/indexer-candidate-job.yaml
kubectl wait --for=condition=complete job/indexer-candidate -n rahbar --timeout=600s
kubectl apply -f k8s/base/api-candidate-deployment.yaml
kubectl rollout status deployment/api-candidate -n rahbar --timeout=300s

# 2. Run the Part B suite Job against it; a gate FAIL stops here and nothing is rolled out
#    (screenshot: the candidate stopped by the gate, `kubectl rollout history deployment/api`
#    unchanged)

# 3. Gate passed: release to the live Deployment with a rolling update
kubectl annotate deployment/api -n rahbar kubernetes.io/change-cause="release rahbar-candidate" --overwrite
kubectl set env deployment/api -n rahbar CHROMA_COLLECTION=rahbar-candidate
kubectl rollout status deployment/api -n rahbar --timeout=300s
kubectl rollout history deployment/api -n rahbar

# 4. The release turns out bad: reverse it
kubectl rollout undo deployment/api -n rahbar
kubectl rollout status deployment/api -n rahbar --timeout=300s

# 5. A new trace shows the previous collection and embedding version
kubectl port-forward svc/api -n rahbar 8000:8000 &
curl -s -X POST localhost:8000/api/ask -H 'Content-Type: application/json' \
  -d '{"question":"What CGPA puts a student on academic warning?"}'      # note "request_id"
kubectl logs -n rahbar -l app.kubernetes.io/name=api --tail=-1 | python scripts/trace_lookup.py <request_id> --stdin
# -> Collection: rahbar ... Embedding: nomic-embed-text [version nomic-embed-text@...] via ollama
```

`maxUnavailable: 0` keeps every old pod serving until a new pod passes `/readyz`, and
`/readyz` refuses a missing or empty collection. A release pointing at a collection
that was never built therefore never takes traffic: `rollout status` times out and
`rollout undo` restores the previous ReplicaSet.

## 5. F4: observability on the cluster

```bash
kubectl logs -n rahbar -l app.kubernetes.io/name=api --tail=-1 | grep '"msg": "trace"'            # one JSON line per query
kubectl logs -n rahbar -l app.kubernetes.io/name=api --tail=-1 | python scripts/trace_lookup.py <trace_id> --stdin
kubectl cp rahbar/$(kubectl get pod -n rahbar -l app.kubernetes.io/name=api -o jsonpath='{.items[0].metadata.name}'):/traces/traces.jsonl traces/traces.jsonl
python scripts/trace_summary.py --file traces/traces.jsonl --window 3600 --output eval/results/trace_summary.json
kubectl port-forward svc/api -n rahbar 8000:8000 &
curl -s localhost:8000/metrics | grep -E 'rahbar_(stage_seconds|top1_similarity|injections_flagged|abstentions|cache_hits)'
```

## 6. F5: measuring resources

Take the numbers while each workload is busy, then copy them into the report and set
requests near the observed steady state and limits above the observed peak:

```bash
kubectl top pod -n rahbar --containers                  # during a burst of /api/ask calls
kubectl top pod -n rahbar --containers | grep -E 'indexer|reindex|eval-suite'   # while the Jobs run
kubectl describe node | grep -A8 'Allocated resources'
```
