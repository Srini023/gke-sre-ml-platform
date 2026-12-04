# Day 20 – vLLM on CPU on GKE: baseline, two incidents, benchmark

**Date:** 4 Dec 2026
**Result:** Qwen3-0.6B served by vLLM 0.29 on a GKE CPU node (n2-standard-8 Spot, europe-west3-a), benchmarked with
[`tools/llm-bench`](../tools/llm-bench) and cross-checked against vLLM's own metrics. Two real deployment failures found
and fixed. Cluster destroyed and verified afterwards.

## Setup

| Item | Value |
|---|---|
| Cluster | Terraform, zonal GKE, 1 node **n2-standard-8 Spot** (8 vCPU, 32 GB), no GPU pool |
| Server | vLLM 0.29.0 CPU image, OpenAI-compatible API on port 8000 ([`k8s/llm/vllm-cpu.yaml`](../k8s/llm/vllm-cpu.yaml)) |
| Model | `Qwen/Qwen3-0.6B`, bf16, max context 2048 |
| Client | `llm-bench` through `kubectl port-forward` |

```bash
cd infra/gcp
terraform plan -input=false -var machine_type=n2-standard-8 -var enable_gpu_pool=false -out=tfplan
terraform show -no-color tfplan | grep -E 'google_container_node_pool|machine_type|spot'   # read before apply
terraform apply -input=false tfplan
$(terraform output -raw get_credentials)
kubectl apply -f k8s/llm/vllm-cpu.yaml
kubectl -n llm port-forward svc/vllm 8000:8000
python3 tools/llm-bench/llm_bench.py --requests 5  --concurrency 1 --max-tokens 128
python3 tools/llm-bench/llm_bench.py --requests 20 --concurrency 4 --max-tokens 128
```

## Results

| | Concurrency 1 | Concurrency 4 |
|---|---|---|
| TTFT p50 / p95 | 1.82 s / 1.98 s | 2.39 s / 2.60 s |
| TPOT (per user) | 64.6 ms/token (about 15 tokens/s) | 162 ms/token (about 6 tokens/s) |
| Throughput (all users) | 12.7 tokens/s | **22.5 tokens/s** |
| Failed requests | 0 / 5 | 0 / 20 |

**Reading it**

- **Batching trades latency for throughput:** 4 parallel users raised total output 1.8x, but each user waited longer
  for the first token and saw text stream 2.5x slower. Concurrency is a tuning knob between cost per token and user
  latency, and an SLO decides where to set it.
- **CPU is a baseline, not a product:** about 2 s TTFT for a short prompt is far above a typical interactive target
  (around 500 ms). Day 21 repeats the same runs on one NVIDIA L4.

**Cross-check against the server**

| Check | llm-bench | vLLM `/metrics` |
|---|---|---|
| Output tokens | 30 (smoke test) + 640 + 2560 = **3230** | `vllm:generation_tokens_total` = **3230** |
| Mean TTFT | about 1.8–2.4 s | `time_to_first_token_seconds_sum / _count` = 31.64 / 26 = **1.22 s** |

Token counts match exactly. The TTFT gap is client-side overhead: requests travel through `kubectl port-forward`
(a tunnel via the API server), and the client waits for the first visible text. **Always say where latency was
measured.**

vLLM bound its compute threads to 3 cores (one per physical core, minus one reserved), which caps CPU performance on
an 8-vCPU VM.

## Incident 1: CrashLoopBackOff, exit code 1 – Kubernetes service links overwrote `VLLM_PORT`

| | |
|---|---|
| Symptom | Container ran about 60 s, exited with code 1, `CrashLoopBackOff`; startup probe `connection refused` |
| First error seen | `RuntimeError: Engine core initialization failed. See root cause above.` (API server process) |
| Root cause (worker log) | `ValueError: VLLM_PORT 'tcp://34.118.227.39:8000' appears to be a URI` |
| Why | Kubernetes injects service-link env vars for every Service in the namespace. A Service named `vllm` produces `VLLM_PORT=tcp://<ip>:8000`, which collides with vLLM's own `VLLM_PORT` setting |
| Fix | `enableServiceLinks: false` in the pod spec (clients use DNS, not these env vars) |

```bash
kubectl -n llm describe pod -l app=vllm | sed -n '/Last State:/,/Ready:/p;/Events:/,$p'   # exit code 1, not 137
kubectl -n llm logs deploy/vllm --previous | sed -n '1,80p'                               # root cause was above the last trace
kubectl -n llm exec deploy/vllm -- sh -c 'env | grep -c "^VLLM_PORT="'                     # 0 after the fix
```

**Lesson:** the last error in a log is often a wrapper. Read upward to the first failing process (here the worker,
not the API server).

## Incident 2: rollout deadlock – new pod Pending on a full node

| | |
|---|---|
| Symptom | After patching the fix, `rollout status` timed out; new pod `Pending`, old pod still crash-looping |
| Cause | Default `RollingUpdate` starts the new pod before removing the old one. Each pod requests 6 CPUs and the node has about 7.9, so the new pod cannot fit (`Insufficient cpu`). With 1 replica, `maxUnavailable` rounds down to 0, so the old pod is never removed first |
| Fix | `strategy: type: Recreate` – stop the old pod, then start the new one. Right for a single pod that needs most of a node |

```bash
kubectl -n llm patch deploy vllm --type=merge -p '{"spec":{"strategy":{"type":"Recreate","rollingUpdate":null}}}'
kubectl diff -f k8s/llm/vllm-cpu.yaml        # empty: repo manifest matches the live Deployment
```

Both fixes are in `vllm-cpu.yaml` and `vllm-gpu.yaml`.

## Teardown

```bash
terraform plan -destroy -input=false -var machine_type=n2-standard-8 -out=destroy.tfplan   # 9 to destroy
terraform apply -input=false destroy.tfplan
gcloud container clusters list ; gcloud compute instances list | wc -l ; python3 tools/gke-guard/gke_guard.py
```

Result: 0 clusters, 0 instances, no lab VPC, `gke-guard: OK`.

## Interview questions

1. **What are TTFT and TPOT, and which matters more?** TTFT is the wait before the first token; TPOT is the time per
   token after that. Chat users notice TTFT most; long answers depend on TPOT. Both belong in an SLO.
2. **Why did throughput rise but latency get worse with 4 users?** vLLM batches requests (continuous batching). The
   hardware does more total work per second, but each request shares it.
3. **Your benchmark and the server disagree on TTFT. Which is right?** Both, for different things: the server measures
   from when it receives the request; the client includes network and proxy time. Report where you measured.
4. **A pod exits with code 1 and the trace says "see root cause above". What do you do?** Read the previous
   container's full log upward to the first failing process; here a worker failed on a bad `VLLM_PORT` value.
5. **What are Kubernetes service-link env vars and when do they hurt?** Variables like `<SERVICE>_PORT` injected for
   each Service. They collide with apps that read env vars of the same name; disable with `enableServiceLinks: false`.
6. **Why did the rollout hang, and when do you use `Recreate`?** RollingUpdate needed room for two 6-CPU pods on one
   node. Use `Recreate` for single-replica pods that need most of a node, accepting brief downtime.
