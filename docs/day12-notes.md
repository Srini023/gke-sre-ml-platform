# Day 12 – Prometheus Metrics, Grafana Dashboard as Code, k6 Load Test

**Date:** 19 Nov 2026 · **Cluster:** GKE `sre-ml-gke`, spot e2-standard-2, europe-west3-a · **Commits:** `151f4b4`, `8ad3f31`

Day 12 made the iris API measurable. It now exposes RED metrics (rate, errors, duration), Prometheus scrapes them through a ServiceMonitor shipped in the app's own Helm chart, and a Grafana dashboard stored as code shows them under k6 load.

## Results

| Item | Result |
|---|---|
| Metrics | `http_requests_total`, `http_request_duration_seconds`, `iris_predictions_total` on `/metrics` |
| Scraping | ServiceMonitor `iris`, every 15 s; target UP in Prometheus |
| Dashboard | `iris API - RED`: request rate by status, 5xx ratio, p50/p95/p99, predictions by species |
| Load (k6, in-cluster) | About 47 req/s, median about 13 ms, p95 145 ms (k6) against about 200 ms (Prometheus estimate) |
| Tests | 4 pytest tests pass, including a metrics test |

![Prometheus targets](images/day12-prometheus-targets.png)

![Grafana RED dashboard](images/day12-grafana-iris-red.png)

*Two k6 runs at about 16:26 and 16:35. The 5xx panel shows "No data" because this screenshot was taken before the `or vector(0)` fix (see Errors and fixes).*

## Concepts

| Term | Meaning |
|---|---|
| RED | Rate (requests per second), Errors (failed share), Duration (latency): the three signals for a request-driven service |
| Counter | Only goes up; use `rate()` to get per-second values |
| Histogram | Counts observations into buckets (`le` = less than or equal) plus `_sum` and `_count`; percentiles come from `histogram_quantile()` |
| Cardinality | Number of distinct label combinations. Labels use the route template (`/predict`), never raw paths or user IDs. |
| ServiceMonitor | Prometheus Operator object that tells Prometheus which Service and port to scrape |

## What was built

| File | Purpose |
|---|---|
| `app/main.py` | Middleware records a counter and histogram per request, labelled by method, route template and status; skips `/metrics`; counts exceptions as 500 |
| `app/requirements.txt` | Adds `prometheus-client` |
| `app/test_main.py` | Test that `/metrics` counts predictions |
| `observability/kube-prometheus-stack/values.yaml` | 6h retention, small resource requests, selectors open to all namespaces, control-plane scrapes GKE hides turned off |
| `k8s/helm/iris-api/templates/service.yaml` | Adds the `app` label and a named port `http`, which the ServiceMonitor needs |
| `k8s/helm/iris-api/templates/servicemonitor.yaml` | ServiceMonitor, rendered only if the Prometheus Operator CRD exists |
| `observability/dashboards/iris-red.yaml` | Grafana dashboard as a ConfigMap labelled `grafana_dashboard: "1"`, picked up by the Grafana sidecar |
| `loadtest/iris.js` | k6: ramp to 20 VUs, about 10% invalid bodies, accepts 200 or 422 |

Key settings in `values.yaml` for kube-prometheus-stack:

```yaml
prometheus:
  prometheusSpec:
    retention: 6h
    serviceMonitorSelectorNilUsesHelmValues: false
    podMonitorSelectorNilUsesHelmValues: false
    ruleSelectorNilUsesHelmValues: false
kubeControllerManager: {enabled: false}
kubeScheduler: {enabled: false}
kubeEtcd: {enabled: false}
kubeProxy: {enabled: false}
```

The three `NilUsesHelmValues: false` settings let Prometheus pick up ServiceMonitors and rules from any release, not only its own. GKE manages the control plane, so those scrape targets would only ever show as down.

## Commands

```bash
# Monitoring stack
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm upgrade --install kps prometheus-community/kube-prometheus-stack --version 93.4.1 \
  -n monitoring --create-namespace -f observability/kube-prometheus-stack/values.yaml --wait --timeout 10m

# App with ServiceMonitor, then dashboard
helm upgrade --install iris k8s/helm/iris-api -n iris --create-namespace --atomic
kubectl -n iris get servicemonitor
kubectl apply -f observability/dashboards/iris-red.yaml

# UIs
kubectl -n monitoring port-forward svc/prometheus-operated 9090 &
kubectl -n monitoring port-forward svc/kps-grafana 3000:80 &

# Load test inside the cluster (spreads load over both pods)
kubectl -n iris run k6 --rm -i --restart=Never --image=grafana/k6:latest -- run - < loadtest/iris.js
```

PromQL used in the dashboard:

```promql
sum by (status) (rate(http_requests_total{route="/predict"}[1m]))

(sum(rate(http_requests_total{route="/predict",status=~"5.."}[1m])) or vector(0))
  / sum(rate(http_requests_total{route="/predict"}[1m]))

histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{route="/predict"}[1m])))
```

## Errors and fixes

| Problem | Cause | Fix |
|---|---|---|
| ServiceMonitor found no targets | Service had no `app` label and an unnamed port | Added the label and `name: http` to the Service |
| Load hit one pod only | `kubectl port-forward` pins to a single pod | Ran k6 as a pod inside the cluster against the Service DNS name |
| p95 about 200 ms in Grafana, 145 ms in k6 | No bucket between 0.1 and 0.25; `histogram_quantile` interpolates linearly | Added buckets at 0.15 and 0.2 on Day 13 |
| 5xx panel showed "No data" | With no 5xx, the numerator series doesn't exist | `or vector(0)` on the numerator |
| `tail -3` hid the Terraform plan summary | The summary isn't always in the last lines | `terraform show <plan> \| grep Plan:` |
| Windows screenshot path typed into bash | `\\wsl$` is a Windows path | Use `/mnt/c/Users/user/OneDrive/Pictures/Screenshots/` |

## Interview questions

**Why RED and not CPU for a service dashboard?** Users feel errors and latency, not CPU. RED describes the user's experience. Resource metrics explain causes.

**Why label by route template, not path?** `/predict/123` and `/predict/456` would each create new series; templates keep cardinality bounded.

**Why ship the ServiceMonitor in the app chart?** Monitoring is versioned and deployed with the service, so a new service can't go live without being scraped.

**Why did k6 and Prometheus disagree on p95?** Prometheus estimates percentiles from buckets, interpolating inside the 0.1–0.25 s bucket. k6 measured each request. Add bucket edges near the values you care about.
