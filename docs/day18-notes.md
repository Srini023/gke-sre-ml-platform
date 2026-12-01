# Day 18 – GCP billing and GPU quota, Kubernetes troubleshooting drill 2

**Date:** 1 Dec 2026
**Result:** billing account upgraded with guardrails, GPU quota request in review, and 7 new Kubernetes
failure modes diagnosed and fixed on a local kind cluster ([`k8s/drills/broken2.yaml`](../k8s/drills/broken2.yaml)).

## 1. Billing and GPU decision

| Item | Finding / decision |
|---|---|
| Free-trial credit | Over 99% still unused; it expires about 91 days after sign-up (early January 2027) |
| Upgrade | Upgraded to a paid billing account on 1 Dec. Credit is used first; the card pays only after it runs out |
| GPU quota | `GPUS_ALL_REGIONS` = **0** (project-wide cap). Regional `NVIDIA_T4_GPUS` / `NVIDIA_L4_GPUS` = 1 in europe-west4 and europe-west1. Requested 0 → 1; **approved the same day (1 Dec)** |
| Budget | `COSTCONTROL`: ₹1,000/month, alerts at 50/90/100%, gross cost (credits not subtracted) |
| Spend cap | Considered and rejected: eligible services are only Cloud Run, Cloud Run Functions, Gemini API and Vertex AI, not Compute Engine or GKE |
| Main control | Destroy after every lab, verify with the check loop and `gke-guard` |

**Lesson:** quotas are checked at every level. A regional GPU quota of 1 is useless while the
project-wide `GPUS_ALL_REGIONS` is 0; the stricter limit wins.

```bash
# describe commands do not accept --filter: flatten and grep instead
gcloud compute project-info describe --flatten=quotas \
  --format="csv[no-heading](quotas.metric,quotas.limit,quotas.usage)" | grep GPUS_ALL_REGIONS
gcloud compute regions describe europe-west4 --flatten=quotas \
  --format="csv[no-heading](quotas.metric,quotas.limit,quotas.usage)" | grep -E "NVIDIA_(T4|L4)_GPUS"
```

## 2. Kubernetes troubleshooting drill 2

Seven workloads in namespace `drill2`, one fault each, all different from Day 16.

```bash
kind create cluster --name drill2
kubectl apply -f k8s/drills/broken2.yaml
kubectl get pods,svc,pvc -n drill2 -o wide
# ... diagnose and fix (below) ...
kind delete cluster --name drill2
```

| # | Workload | Symptom | Evidence | Root cause | Fix |
|---|---|---|---|---|---|
| 1 | inventory | `CreateContainerConfigError` | `secret "inventory-db" not found` | `secretKeyRef` to a missing Secret; container can't be configured, so no logs | Create the Secret; the kubelet retries and starts it without a redeploy |
| 2 | web | Running, endpoints exist, `Connection refused` | EndpointSlice port 8080; container listens on 80 | Service `targetPort: 8080` | Patch `targetPort` to 80 |
| 3 | uploads | Pod `Pending`, PVC `Pending` | `storageclass "fast-ssd" not found`; `unbound immediate PersistentVolumeClaims` | PVC asks for a StorageClass that doesn't exist (only `standard`) | `storageClassName` is immutable: delete and recreate the PVC with `standard` |
| 4 | billing | `Init:0/1` | `logs -c wait-for-db`: `NXDOMAIN` for `billing-db` | Init container waits for a Service that doesn't exist | Deploy and expose `billing-db`; init exits 0 and the app starts |
| 5 | search | `CrashLoopBackOff`, exit code **0** | `Liveness probe failed: ... 404`; `Killing ... failed liveness probe` | Liveness probe on `/health`, which nginx doesn't serve | Probe path `/` (template change, so a new pod) |
| 6 | reporter | `1/1 Running`, but useless | Logs: `pods is forbidden` (403); `auth can-i list pods` = no | ServiceAccount has no RBAC permissions | Role `pod-reader` (get, list pods) + RoleBinding, namespace-scoped |
| 7 | gpu-batch | `Pending`, no node | `didn't match Pod's node affinity/selector` | `nodeSelector: accelerator=nvidia-l4`; no node has that label | Remove the selector (the job needs no GPU). Labelling the node would lie to the scheduler |

### Patterns worth remembering

| Pattern | Meaning |
|---|---|
| Exit code 0 + `CrashLoopBackOff` + `Killing` events | Not a crash: a liveness probe is killing a healthy process |
| Readiness fails | Removed from endpoints, **not** restarted (Day 16 `payments`) |
| Liveness fails | Container **restarted** (today's `search`) |
| No endpoints vs endpoints on the wrong port | Selector problem (Day 16 `catalog`) vs `targetPort` problem (today's `web`) |
| `NXDOMAIN` | The Service name or namespace doesn't exist; a Service with no pods still resolves |
| 401 vs 403 | Not authenticated vs authenticated but not authorised |
| Three kinds of `Pending` | `Insufficient cpu` (capacity) · unbound PVC (storage) · node affinity/selector (placement) |

### Commands that did the work

```bash
kubectl describe pod -n drill2 -l app=<app> | sed -n '/State:/,/Ready:/p;/Events:/,$p'
kubectl logs -n drill2 deploy/<app> -c <init-container>          # init containers need -c
kubectl get endpointslices -n drill2 -l kubernetes.io/service-name=web
kubectl describe pvc <name> -n drill2
kubectl auth can-i list pods -n drill2 --as=system:serviceaccount:drill2:reporter
kubectl patch svc web -n drill2 --type=json -p='[{"op":"replace","path":"/spec/ports/0/targetPort","value":80}]'
kubectl create role pod-reader -n drill2 --verb=get,list --resource=pods
kubectl create rolebinding reporter-pod-reader -n drill2 --role=pod-reader --serviceaccount=drill2:reporter
```

### Link to the GPU lab (Days 20–21)

On GKE, a GPU pod needs all three of: a node selector for `cloud.google.com/gke-accelerator`, a
toleration for the `nvidia.com/gpu` taint, and `resources.limits: nvidia.com/gpu: 1`. Missing any of them
gives the same `Pending` as fault 7, and quota problems show up as a node pool that never scales.

## Interview questions

1. **A pod is in CrashLoopBackOff but the exit code is 0. What's going on?** Something is stopping it
   cleanly, usually a failing liveness probe. Check Events for `Killing ... failed liveness probe`.
2. **Readiness vs liveness probe?** Readiness gates traffic; liveness restarts. A wrong liveness probe can
   restart-loop a healthy fleet during a slow dependency and turn a blip into an outage.
3. **`CreateContainerConfigError` – where do you look?** Events: a missing Secret, ConfigMap or key. There
   are no logs because the process never started.
4. **A Service has endpoints but connections are refused.** Compare the EndpointSlice port with the
   container port: wrong `targetPort`.
5. **A pod is stuck at `Init:0/1`.** `kubectl logs <pod> -c <init-container>`; usually a missing
   dependency, wrong name, or a migration that fails.
6. **Three reasons a pod stays Pending, and how to tell them apart?** The `FailedScheduling` message:
   insufficient resources, unbound PVC, or affinity/selector/taint mismatch.
7. **A job gets 403 from the Kubernetes API.** RBAC: check with `kubectl auth can-i --as=system:serviceaccount:<ns>:<sa>`,
   fix with a least-privilege Role and RoleBinding.
8. **Why can't my GPU node pool scale even though the regional quota is 1?** The project-wide
   `GPUS_ALL_REGIONS` quota is 0; every quota level is enforced.
