# Project charter

## Purpose

This project shows how to run an ML inference API reliably on Kubernetes, with everything as code: infrastructure, delivery, monitoring and SLOs. Every reliability claim is checked with a deliberate failure drill.

## Service

| Item | Value |
|---|---|
| Service | `iris-api`: FastAPI model server returning an iris species prediction |
| User-facing endpoint | `POST /predict` |
| Platform | GKE Standard, zonal, spot nodes, europe-west3 |
| Delivery | Helm chart `k8s/helm/iris-api`, synced by ArgoCD |
| Monitoring | kube-prometheus-stack; ServiceMonitor and PrometheusRule shipped in the chart |

## Service level objectives

30-day rolling window, measured on `route="/predict"` only.

| SLO | SLI | Objective | Error budget |
|---|---|---|---|
| Availability | Share of requests not returning 5xx | 99.5% | 0.5% of requests (about 3.6 h of full outage in 30 days) |
| Latency | Share of requests completing in 250 ms or less | 95% | 5% of requests |

- 4xx responses (for example 422 for invalid input) are client errors and count as good for availability.
- Latency is measured server-side from the `http_request_duration_seconds` histogram, using the exact `le="0.25"` bucket.
- `/healthz`, `/readyz` and `/metrics` are excluded.

## Alerting policy

| Alert | Condition | Severity | Expected response |
|---|---|---|---|
| Fast burn | Burn rate above 14.4× over 1h and 5m | page | Act now: check recent changes, mitigate (usually roll back) |
| Slow burn | Burn rate above 6× over 6h and 30m | ticket | Investigate in working hours |

A burn rate of 14.4× spends 2% of the 30-day budget in one hour; 6× spends 5% in six hours.

## Error budget policy

| Budget left in the window | Release policy |
|---|---|
| More than 50% | Normal releases |
| 25–50% | Releases continue; each must have a tested rollback |
| Less than 25% | Only reliability fixes and changes that reduce risk |
| Exhausted | Freeze feature releases until the budget recovers; write a postmortem for the incidents that spent it |

## Acceptance criteria

The platform is considered working when all of these hold:

1. `terraform apply` builds the full stack from an empty project, and `terraform destroy` removes all of it; `gke-guard` then reports no clusters.
2. A change merged to `main` reaches the cluster through ArgoCD without manual `kubectl` or `helm` commands.
3. Prometheus shows the iris target up and loads 8 SLO recording rules and 4 alerts.
4. A latency fault (`FAULT_LATENCY_MS=400`) fires the latency page within 10 minutes; the page clears within 10 minutes of rollback.
5. An error fault (`FAULT_ERROR_RATE=0.2`) fires the availability page within 15 minutes; the page clears within 10 minutes of the fix.
6. `tools/slo-report` prints the remaining error budget for both SLOs.
7. All Python tests pass.

Criteria 4 and 5 were met on 21 Nov 2026: pages fired in about 3 and 9 minutes, and cleared within minutes of recovery ([Day 13 notes](day13-notes.md)).

## Out of scope

- Multi-region or multi-cluster failover
- Real user traffic or personal data
- Production on-call routing (Alertmanager uses the default `null` receiver in the lab)

## Constraints

- Cost: spot nodes, short sessions, `terraform destroy` at the end of every session.
- Security: least-privilege node service account, Workload Identity, no keys, state or credentials in git.
