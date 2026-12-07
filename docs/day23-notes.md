# Day 23 – canary-check: an automated judge for canary releases

**Date:** 7 Dec 2026
**Result:** [`canary-check`](../tools/canary-check), a standard-library Python tool that Argo Rollouts runs as an
analysis Job. It compares the canary with the stable version on error rate and p99 latency from Prometheus and
exits 0 (promote), 1 (roll back), 2 (inconclusive) or 3 (error). 19 tests, commit 865bd6a. Also the first timed
Python drill from the plan. No cluster today; the live test is on Day 26.

## 1. Canary releases in one paragraph

A canary sends a small share of real traffic to the new version, measures it against the old one, and continues
only if the numbers say it is safe; otherwise it rolls back automatically. A rolling update is gradual but not
judged: it moves on as soon as pods are *ready*, and ready means "the process is up", not "users are served well".

| Strategy | Blast radius of a bad release | Rollback |
|---|---|---|
| Recreate | everyone, with downtime | redeploy |
| Rolling update | grows to everyone, no pause to judge | roll back the Deployment |
| Blue/green | everyone at the switch | switch back |
| **Canary + analysis** | **the canary share, for a few minutes** | **automatic on a failed analysis** |

How the pieces fit:

```text
Rollout  steps: setWeight 10 -> pause -> analysis -> setWeight 50 -> pause -> analysis -> promote
  stable ReplicaSet  (rollouts-pod-template-hash=5c4b3a2d1)  <- 90%
  canary ReplicaSet  (rollouts-pod-template-hash=7d9f8c6b5)  <- 10%
AnalysisTemplate (Job provider): runs canary-check with both hashes
  exit 0 -> continue | non-zero -> abort, traffic back to stable
ServiceMonitor podTargetLabels: [rollouts-pod-template-hash]  -> Prometheus can split metrics by version
```

## 2. canary-check design

**No Kubernetes client.** The plan suggested the Kubernetes Python client to find the pods. Argo can pass both
pod-template hashes into the Job (`podTemplateHashValue: Latest / Stable`), so the tool needs only the Prometheus
HTTP API: no dependency, no ServiceAccount or Role for the Job, one failure mode.

| Check | Rule (default) | Catches |
|---|---|---|
| traffic | canary requests >= 100 in the window, else INCONCLUSIVE | judging on noise |
| error-rate | canary 5xx <= 1% | an SLO-breaking release |
| error-vs-base | canary 5xx <= stable 5xx + 0.5% | a release worse than what runs now |
| p99 | canary p99 <= 250 ms | an SLO-breaking release |
| p99-vs-base | canary p99 <= stable p99 x 1.2 | a regression **before** the SLO breaks |

- Comparisons with stable are skipped, not failed, when stable has no traffic (first rollout).
- Missing canary latency data is a FAIL; Prometheus down is ERROR (exit 3). Nothing unjudged ever passes.
- **Input safety:** every value that reaches a query is checked against an allow-list first. A value like
  `abc"} or vector(1)` would close the selector and could make checks pass; the tool exits 3 before sending any query.

### The queries

```promql
sum(increase(http_requests_total{namespace="iris",route="/predict",rollouts_pod_template_hash="7d9f8c6b5"}[5m]))
sum(increase(http_requests_total{...,status=~"5.."}[5m]))
histogram_quantile(0.99, sum by (le) (rate(http_request_duration_seconds_bucket{...}[5m])))
```

- `increase` / `rate` handle counter resets; the raw counter value means nothing across pods and restarts.
- `sum by (le)` merges histogram buckets across pods first: percentiles cannot be averaged.
- `histogram_quantile` interpolates inside a bucket, so bucket bounds near the SLO matter (Day 13 added 0.15 and 0.2 s).

## 3. Tests (19)

| Group | What is proven |
|---|---|
| Verdicts | healthy canary passes; the Day 13 20% error fault and 400 ms latency fault both fail; 190 ms vs 120 ms stable fails under the SLO; low traffic is INCONCLUSIVE; first rollout skips comparisons; no 5xx series = 0 errors; no latency data = FAIL |
| Safety | four injection attempts rejected with no query sent; identical hashes rejected; Prometheus down = ERROR |
| Real HTTP | a local fake Prometheus server: value, empty result, NaN, error status; unreachable port raises |

```bash
(cd tools/canary-check && python -m pytest -q)        # 19 passed
python3 tools/canary-check/canary_check.py --canary-hash 7d9f8c6b5 --stable-hash 5c4b3a2d1 --print-queries
```

## 4. Python drill 1: merge maintenance windows

Convert `"HH:MM"` to minutes, sort, merge in one pass (`start > last_end` starts a new window, otherwise extend with
`max`), convert back; a start after its end raises `ValueError`. **O(n log n)** because the sort dominates; O(n) space.
Lessons: run the code before saying "done", keep the given function name, re-read the requirements, and print the
actual value before guessing why a check fails.

## 5. Interview questions

**Why canary analysis when a rolling update is already gradual?**
A rolling update moves on when pods are ready, not when users are served well. A canary pauses at a small share,
judges real error rate and latency against the running version, and rolls back automatically.

**The analysis passed, then production broke an hour later. What was missed?**
Too little traffic or too short a window for rare failures; unrepresentative traffic; slow failures (leaks, pool
exhaustion, cache warm-up); missing saturation signals; load on shared dependencies growing with each step. Fix with a
longer final pause, saturation checks and alerts as the last line.

**Why compare with stable, not only fixed SLO limits?**
Fixed limits catch SLO breaks; comparing with stable catches regressions early and cancels effects that hit both
versions, such as a traffic peak.

**The canary got 40 requests. What does your check do?**
INCONCLUSIVE, not PASS: one slow request moves p99, and zero errors in 40 proves little. No promotion on no evidence.

**Prometheus is down during analysis. What happens?**
Exit 3, a failed measurement: fail closed for deployments, with a small `failureLimit` to ride out a blip.

**How accurate is a p99 from histogram buckets?**
An interpolated estimate; accuracy depends on bucket bounds near the threshold. Sum buckets by `le` before
`histogram_quantile`; never average percentiles across pods.
