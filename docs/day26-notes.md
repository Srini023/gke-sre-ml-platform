# Day 26 – Live canary test on GKE: promoted, aborted, and two real-world findings

**Date:** 14 Dec 2026 (13:22–15:01 IST)
**Result:** the Argo Rollouts canary from [Day 24](day24-notes.md) was tested live on GKE. A good release went
25% -> 50% -> 100% after two passing [`canary-check`](../tools/canary-check) analyses. A bad release with 20% injected
errors failed its first analysis at 25% (measured error rate 19.59%) and was rolled back automatically. On the way the
test found that keep-alive connections starved the canary of traffic, and a spot node was preempted mid-test.
Cluster destroyed afterwards (9 resources), gke-guard OK.

## 1. Setup

| Item | Value |
|---|---|
| Cluster | `sre-ml-gke`, europe-west3-a, 2 spot nodes, created from a saved plan (9 to add) |
| Monitoring | kube-prometheus-stack 93.4.1 |
| Argo Rollouts | controller from the latest release manifest, kubectl plugin v1.11.0 |
| App | iris chart with `rollout.enabled=true`, `replicaCount=4`, image `71e7a84` |
| Canary | weights 25, 50; pause 2m; window 2m; min 50 requests; errors < 1% and < stable + 0.5%; p99 < 250 ms and < 1.2 x stable; `failureLimit: 0` |
| Load | k6 in-cluster, 10 VUs, about 46 requests/s |

## 2. Results

| Release | Analysis | Outcome |
|---|---|---|
| Good (revision 2, `FAULT_LATENCY_MS=1`) | 25%: PASS, 50%: PASS | Promoted to 100%, Healthy |
| Bad (revision 3, `FAULT_ERROR_RATE=0.2`) | 25%: FAIL on error rate | Aborted, back to stable |

canary-check output at 25%:

```text
GOOD (PASS)                                               BAD (FAIL)
traffic        canary 1327 requests, stable 4224          canary 1342 requests, stable 4139
error-rate     canary 0.00% vs limit 1.00%                FAIL canary 19.59% vs limit 1.00%
error-vs-base  canary 0.00% vs stable 0.00% + 0.50%       FAIL canary 19.59% vs stable 0.00% + 0.50%
p99            canary 46 ms vs limit 250 ms               canary 50 ms vs limit 250 ms
p99-vs-base    canary 46 ms vs stable 59 ms x 1.2         canary 50 ms vs stable 49 ms x 1.2
```

**User impact of the bad release:** 1,342 canary requests x 19.59% = about 263 errors out of about 5,480 requests,
**about 4.8% for roughly 3 minutes**, instead of 20% for everyone until someone noticed.

| AnalysisRun | Result | Why |
|---|---|---|
| `iris-7797f48b65-2-2` | Failed | INCONCLUSIVE: canary served 0 requests (keep-alive) |
| `iris-7797f48b65-2-2.1` | Failed | Same cause after the first retry |
| `iris-7797f48b65-2-2.2` | Successful | Good release at 25%, after `--no-connection-reuse` |
| `iris-7797f48b65-2-5` | Successful | Good release at 50% |
| `iris-56877c596f-3-2` | Failed | Bad release: error rate 19.59% |

## 3. Timeline (IST)

| Time | Event |
|---|---|
| 13:38 | Cluster up, 2 nodes Ready |
| ~13:58 | Argo CRDs installed with `--server-side` after the client-side apply was rejected |
| 14:01 | iris revision 1 as a Rollout, 4 pods Healthy |
| 14:12 | Good release starts: 1 canary pod, 3 stable |
| ~14:14 | Analysis INCONCLUSIVE ("canary served 0 requests, need 50"), automatic abort |
| 14:18:54 | Spot node `...-8xpn` preempted; Prometheus restarted (in-memory data lost), k6 killed, pods rescheduled |
| 14:26 | Retry: INCONCLUSIVE again. Prometheus: stable 2,760 requests/min, canary 0 |
| 14:32 | k6 restarted with `--no-connection-reuse`, retry |
| 14:35 | Canary now gets 665 of 2,808 requests (23.7%); analysis PASS |
| 14:39 | 50% analysis PASS, revision 2 Healthy at 100% |
| 14:40:32 | Bad release starts |
| ~14:43 | Analysis FAIL on error rate, automatic abort |
| 15:01 | Destroy complete (9 resources), gke-guard: no clusters running |

## 4. Findings

### Keep-alive connections starve a new pod (the main finding)

k6 reuses one connection per virtual user. A Kubernetes Service balances **connections, not requests**, so k6's
10 connections stayed on the pods that existed when it connected, and the canary pod never got one. canary-check
correctly answered INCONCLUSIVE and Argo aborted: fail closed worked. Proved in Prometheus:

```bash
kubectl -n monitoring port-forward svc/prometheus-operated 19090:9090
curl -s -G localhost:19090/api/v1/query --data-urlencode \
 'query=sum by (rollouts_pod_template_hash) (increase(http_requests_total{namespace="iris",route="/predict"}[1m]))'
# before: 66f9bfb576 -> 2760, 7797f48b65 missing      after --no-connection-reuse: 2143 and 665 (23.7%)
```

Production relevance: gRPC, HTTP/2 and connection pools behave the same way, so a new version or a scale-up can sit
idle. Fixes: per-request balancing with a traffic router (mesh, Gateway API, ingress), a server-side maximum
connection age, or client-side balancing. The Day 24 runbook now runs k6 with `--no-connection-reuse`.

### Spot preemption mid-test, and checking the timeline before naming a cause

```bash
gcloud compute operations list --filter="operationType=compute.instances.preempted" \
  --format="table(targetLink.basename(), insertTime)"
# gke-sre-ml-gke-primary-pool-72e96e1c-8xpn  2026-12-14T00:48:54-08:00  (14:18:54 IST)
```

The preemption looked like the cause of the INCONCLUSIVE, but the first analysis had already failed at about 14:14,
four minutes earlier. It did explain the confusing evidence afterwards: Prometheus has no persistent volume, so its
restart lost the history. Lesson: line up timestamps before naming a root cause. For production: monitoring on
standard nodes with persistent storage; spot only for interruption-tolerant workloads.

### Smaller fixes

| Problem | Cause | Fix |
|---|---|---|
| Argo CRDs: `metadata.annotations: Too long` | Client-side apply stores the object in a 256 KiB annotation | `kubectl apply --server-side` |
| `helm --wait` returned early | Helm cannot wait on a Rollout | `kubectl argo rollouts status` |
| Port-forward failed silently | Output hidden; local port 9090 likely busy | Foreground, local port 19090 |
| `grep "^Plan:"` found nothing | Terraform colours its output | `terraform show -no-color <plan>` |

## 5. Interview questions

**Did you test the canary for real?**
Yes, on GKE. A good release passed two analyses (p99 46 ms vs stable 59 ms, 0% errors) and was promoted. A release
with 20% injected errors failed at 25% with a measured 19.59% and rolled back, so about 4.8% of requests failed for
about 3 minutes instead of 20% for everyone.

**What went wrong?**
The canary got no traffic because the load generator's keep-alive connections stayed on the old pods. The analysis
returned INCONCLUSIVE and the rollout aborted, which is the safe outcome. I proved the cause in Prometheus (stable
2,760 requests/min, canary 0) and fixed the load test; the canary then got 23.7%.

**Why fail on too little traffic instead of passing?**
No evidence is not good evidence. Promoting without data turns a canary into a slow full rollout.

**What does setWeight 25 mean without a mesh?**
About 25% of pods: 1 of 4. The share is approximate (measured 23.7–24%) and depends on connection balancing. A
traffic router gives exact per-request weights.

**Why did the CRD install fail?**
Client-side apply keeps a copy of the object in the `last-applied-configuration` annotation, capped at 256 KiB; the
Argo CRDs are larger. Server-side apply avoids it.

## 6. Commands

```bash
# cluster
cd infra/gcp
terraform plan -var node_count=2 -out=day26.tfplan && terraform show -no-color day26.tfplan | grep "^Plan:"
terraform apply day26.tfplan
gcloud container clusters get-credentials sre-ml-gke --zone europe-west3-a --project srevert-sri023

# stack, Argo and app: see the Day 24 runbook (section 5)

# canary
helm upgrade iris k8s/helm/iris-api -n iris --reuse-values --set env.FAULT_LATENCY_MS=1   # good
helm upgrade iris k8s/helm/iris-api -n iris --reuse-values --set env.FAULT_ERROR_RATE=0.2 # bad
kubectl argo rollouts get rollout iris -n iris
kubectl argo rollouts retry rollout iris -n iris
kubectl -n iris get analysisrun
kubectl -n iris logs job/$(kubectl -n iris get jobs --sort-by=.metadata.creationTimestamp -o name | tail -1 | cut -d/ -f2)

# teardown
terraform plan -destroy -var node_count=2 -out=destroy.tfplan && terraform show -no-color destroy.tfplan | grep "^Plan:"
terraform apply destroy.tfplan
python3 tools/gke-guard/gke_guard.py   # OK: no GKE clusters running.
```
