# Day 21 – vLLM on an NVIDIA L4 GPU: benchmark, CPU vs GPU, and measuring honestly

**Date:** 5 Dec 2026
**Result:** the same model and API as Day 20, served on one NVIDIA L4 (g2-standard-4 Spot, europe-west3-a).
Up to **97x the CPU throughput**, about **6–7 ms per output token**, and a **server TTFT of 27 ms**.
Benchmarking from inside the cluster exposed about 1.4 s of measurement overhead from `kubectl port-forward`.
Cluster destroyed and verified afterwards; GPU time about 40 minutes.

## Setup

| Item | Value |
|---|---|
| Cluster | Terraform with `-var enable_gpu_pool=true`: primary pool e2-standard-2 Spot (system pods) + **GPU pool g2-standard-4 Spot, 1x NVIDIA L4 (23 GB)** |
| Driver | Installed by GKE (`gpu_driver_version = "LATEST"`): driver 580, CUDA 13.0 |
| Server | `vllm/vllm-openai`, `--gpu-memory-utilization 0.85`, max context 4096 ([`k8s/llm/vllm-gpu.yaml`](../k8s/llm/vllm-gpu.yaml)) |
| Model | `Qwen/Qwen3-0.6B` (same as Day 20) |
| Quotas used | `GPUS_ALL_REGIONS` = 1, `PREEMPTIBLE_NVIDIA_L4_GPUS` (europe-west3) = 1 |

```bash
cd infra/gcp
terraform plan -input=false -var enable_gpu_pool=true -out=tfplan
terraform show -no-color tfplan | grep -E 'google_container_node_pool|machine_type|spot|type += "nvidia|count +=|gpu_driver_version'
terraform apply -input=false tfplan
$(terraform output -raw get_credentials)
kubectl get nodes -L node.kubernetes.io/instance-type,cloud.google.com/gke-spot,cloud.google.com/gke-accelerator
kubectl apply -f k8s/llm/vllm-gpu.yaml
kubectl -n llm exec deploy/vllm -- nvidia-smi
```

Both Day 20 fixes (`enableServiceLinks: false`, `strategy: Recreate`) were already in the manifest: no crash
loop this time. Start-up: about 5.5 min image pull, then about 2.5 min model load and CUDA-graph capture.

## GPU memory

| Item | Value |
|---|---|
| L4 memory | 23 GB; vLLM reserved 18.8 GB up front (85%) |
| Model weights | 1.36 GB |
| **KV cache** | **16.86 GB** – the space for in-flight requests; more KV cache means more users at once |
| CUDA graphs | 86 captured in about 5 s (pre-recorded GPU work that makes each step faster) |

vLLM's own log warned that `--gpu-memory-utilization 0.85` keeps 2 GB unused; on a GPU dedicated to vLLM the
setting can be left unset for a larger KV cache.

## Results

| | CPU c=1 (Day 20) | CPU c=4 (Day 20) | GPU c=1 | GPU c=4 | GPU c=16 |
|---|---|---|---|---|---|
| TPOT | 64.6 ms | 162 ms | 7.0 ms | 6.0 ms | 6.4 ms |
| Throughput via port-forward | 12.7 tok/s | 22.5 tok/s | 53.4 tok/s | 224.9 tok/s | 874.7 tok/s |
| Client TTFT p50 via port-forward | 1.82 s | 2.39 s | 1.40 s | 1.44 s | 1.38 s |
| Server TTFT (mean, vLLM metric) | 1.22 s | | 0.027 s | | |

**Benchmark from inside the cluster (no port-forward):**

| GPU, in-cluster | TTFT p50 / p95 | TPOT | Throughput |
|---|---|---|---|
| c=1 | **22 / 62 ms** | 5.9 ms | 165 tok/s |
| c=16 | **59 / 226 ms** | 6.7 ms | **2,176 tok/s** |

```bash
kubectl -n llm run bench --image=python:3.12-slim --restart=Never --command -- sleep 3600
kubectl -n llm cp tools/llm-bench/llm_bench.py bench:/llm_bench.py
kubectl -n llm exec bench -- python /llm_bench.py --url http://vllm:8000 --requests 64 --concurrency 16 --max-tokens 128
kubectl -n llm delete pod bench
```

## What the numbers say

1. **Per-user streaming is about 10x faster** (TPOT 65 ms to 6–7 ms) and **does not degrade with load**: on CPU,
   4 users slowed each stream 2.5x; on the L4, TPOT stayed at about 6 ms from 1 to 16 users.
2. **Throughput scales with concurrency** on the GPU (165 to 2,176 tokens/s in-cluster), about **97x** the CPU's
   best (22.5 tokens/s).
3. **One L4 serves 16 concurrent users of this model with p95 TTFT of 226 ms**, inside a typical 500 ms target.
4. **Measurement overhead is real:** via `kubectl port-forward`, every request paid about 1.4 s and throughput
   was capped at 875 tokens/s. On CPU this was hidden inside the slow model; on GPU it dominated. In-cluster
   numbers matched the server's own metric (22 ms vs 27 ms). **Measure close to the system, or the tool measures
   itself.**
5. **Token counts matched the server exactly again:** 640 + 2,560 + 8,192 = 11,392 =
   `vllm:generation_tokens_total`.

**Cost:** g2-standard-4 Spot at about $0.73/hour and 2,176 tokens/s (about 7.8 million tokens/hour) is roughly
**$0.09 per million output tokens** at this load, for this small model.

## Finding: the GPU node had no taint

`kubectl describe node` showed `Taints: <none>` on the GPU node, so nothing stopped ordinary pods from being
scheduled onto it (the in-cluster `bench` pod happened to land on the primary node). Fix: an explicit
`nvidia.com/gpu=present:NoSchedule` taint in [`infra/gcp/gpu.tf`](../infra/gcp/gpu.tf); `vllm-gpu.yaml` already
tolerates it. **Don't rely on implicit platform defaults for cost-critical placement.**

## Teardown

```bash
terraform plan -destroy -input=false -var enable_gpu_pool=true -out=destroy.tfplan   # 10 to destroy
terraform apply -input=false destroy.tfplan
gcloud container clusters list ; gcloud compute instances list | wc -l ; python3 tools/gke-guard/gke_guard.py
```

Result: 0 clusters, 0 instances, no lab VPC, `gke-guard: OK`.

## Interview questions

1. **Why did GPU TPOT stay flat from 1 to 16 users when CPU TPOT got 2.5x worse?** Decode is memory-bandwidth
   bound; the GPU has far more bandwidth and parallelism, so batching more sequences adds little time per step
   until compute or KV-cache memory runs out. The CPU was already saturated.
2. **Your client said 1.4 s TTFT, the server said 27 ms. What happened?** Every request went through
   `kubectl port-forward`, a tunnel via the API server. Running the client inside the cluster gave 22 ms, which
   matched the server. Report where you measured, and measure close to the service.
3. **Why does vLLM use 18 GB of GPU memory for a 1.4 GB model?** It reserves memory up front for the KV cache
   (16.9 GB here), which decides how many requests can run at once.
4. **How many users can one L4 serve for this model?** At 16 concurrent users, p95 TTFT was 226 ms and TPOT
   6.7 ms, so 16 fit comfortably within a 500 ms TTFT SLO; the next step would be a sweep (32, 64) to find
   where p95 crosses the SLO.
5. **How do you keep ordinary pods off a GPU node?** A `NoSchedule` taint on the GPU pool plus a toleration only
   on GPU workloads. Don't assume the platform adds it: on this cluster it didn't.
6. **How would you estimate cost per million tokens?** Node price per hour divided by sustained tokens per hour
   at the latency SLO: about $0.09 per million here.
