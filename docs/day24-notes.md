# Day 24 – Argo Rollouts canary for the iris chart, judged by canary-check

**Date:** 8 Dec 2026
**Result:** the iris Helm chart can now deploy as an Argo Rollouts canary (25% -> 50% -> 100%), with every step judged
by [`canary-check`](../tools/canary-check) running as an analysis Job. Off by default: with `rollout.enabled=false` the
rendered output is byte-for-byte the same as before. CI renders both modes. Commit 54cc923, CI run #29 green.
No cluster today: the live test with a fault and an automatic rollback is on Day 26 (Saturday).

## 1. What changed in the chart

| File | Change | Why |
|---|---|---|
| `templates/_helpers.tpl` | New `iris.podTemplate` | Deployment and Rollout share one pod spec, so they cannot drift |
| `templates/deployment.yaml` | Renders only when `rollout.enabled` is false | One workload object at a time |
| `templates/rollout.yaml` | New `Rollout`: for each weight, `setWeight` -> `pause` -> `analysis` | The canary steps |
| `templates/analysistemplate.yaml` | New `AnalysisTemplate` (Job provider) + `ConfigMap` with the script | Runs `canary-check` with the two pod hashes |
| `templates/servicemonitor.yaml` | `podTargetLabels: [rollouts-pod-template-hash]` when rollouts are on | Prometheus can split metrics by version |
| `values.yaml` | `rollout:` block: weights, pause, analysis limits | Tunable without editing templates |
| `files/canary_check.py` | Copy of the tool, mounted into the Job | No image to build or pull from a registry |

```text
helm upgrade --set env.FAULT_ERROR_RATE=0.2   (any pod-template change starts a canary)
  Rollout: setWeight 25 -> pause 2m -> analysis -> setWeight 50 -> pause 2m -> analysis -> 100%
  analysis = Job: python canary_check.py --canary-hash {{args.canary-hash}} --stable-hash {{args.stable-hash}}
             args filled by Argo: podTemplateHashValue Latest / Stable
  exit 0 -> next step | non-zero (fail, inconclusive, error) -> abort, all traffic back to stable
```

## 2. Design decisions

- **A toggle, not a fork.** `rollout.enabled` switches the workload kind; the pod spec lives once in a helper.
  Proven by rendering before and after with the default values: `diff` printed nothing.
- **Hashes from Argo, not the Kubernetes API.** `podTemplateHashValue: Latest / Stable` passes both hashes into the
  Job, so it runs with `automountServiceAccountToken: false` and needs no RBAC.
- **Script in a ConfigMap, guarded by a drift test.** Helm can only read files inside the chart, so the chart carries
  a copy. `test_helm_chart_copy_matches_the_tool` fails CI if the copy and `tools/canary-check` ever differ.
- **Fail closed.** `failureLimit: 0`: a FAIL, an INCONCLUSIVE (too little traffic) or an ERROR (Prometheus down)
  aborts the rollout. A delayed release is cheaper than an unjudged one.
- **Window no longer than the pause** (`2m`), so each analysis measures only the current step.
- **No traffic router yet.** Without a mesh or ingress integration, Argo approximates weight by the share of canary
  pods behind the Service: with 4 replicas, 25% = 1 canary pod. Precise weights need a traffic router (Istio, an
  ingress controller or Gateway API) – a later step.

## 3. A CI trap found while writing the check

```bash
set -e; ! false; echo "still running"      # prints "still running"
```

`set -e` ignores commands negated with `!`. A CI line like `! grep -q "kind: Deployment" rendered.yaml` can therefore
**never fail the job**. The check uses an explicit `if grep ...; then exit 1; fi` instead – another silent failure
caught before it shipped, like the shutdown hook on Day 22.

## 4. Verification

```bash
helm template iris k8s/helm/iris-api --api-versions monitoring.coreos.com/v1 > /tmp/before.yaml   # old chart
# ...copy new files...
helm lint k8s/helm/iris-api                                                                       # 0 failed
helm template iris k8s/helm/iris-api --api-versions monitoring.coreos.com/v1 > /tmp/after.yaml
diff /tmp/before.yaml /tmp/after.yaml && echo "DEFAULT RENDER UNCHANGED"
helm template iris k8s/helm/iris-api --api-versions monitoring.coreos.com/v1 --set rollout.enabled=true \
  | grep -E "^kind:"     # ConfigMap, Service, AnalysisTemplate, PrometheusRule, Rollout, ServiceMonitor
(cd tools/canary-check && python -m pytest -q)                                                    # 20 passed
```

## 5. Runbook for Day 26 (live on GKE)

Tested live on 14 Dec 2026 (see [Day 26](day26-notes.md)); three fixes from that run are marked FIX.

```bash
# cluster + kube-prometheus-stack as on Day 13, then the Argo Rollouts controller and kubectl plugin
kubectl create namespace argo-rollouts
# FIX: --server-side. Client-side apply stores the whole object in an annotation (256 KiB limit) and the
# Rollout/Analysis CRDs are larger, so they are rejected with "metadata.annotations: Too long".
kubectl apply --server-side -n argo-rollouts \
  -f https://github.com/argoproj/argo-rollouts/releases/latest/download/install.yaml
kubectl get crd | grep argoproj.io          # expect 5 CRDs
# kubectl-argo-rollouts plugin: download from the same release page, install to /usr/local/bin

# 1. first install as a Rollout (the first revision goes straight to 100%, no analysis)
helm upgrade --install iris k8s/helm/iris-api -n iris --create-namespace \
  --set rollout.enabled=true --set replicaCount=4
# FIX: helm --wait does not understand Rollouts; wait with the plugin instead
kubectl argo rollouts status iris -n iris --timeout 3m
# in a second terminal (-i is needed so k6 reads the script from stdin, as on Day 13)
# FIX: --no-connection-reuse. Services balance per connection; with keep-alive, k6's connections stay on the
# old pods and a new canary pod gets no traffic, so the analysis is INCONCLUSIVE (0 canary requests).
kubectl -n iris run k6 --rm -i --restart=Never --image=grafana/k6:latest -- \
  run --no-connection-reuse --vus 10 --duration 30m - < loadtest/iris.js

# 2. good release: change something harmless -> expect 25% -> 50% -> 100% with two passing analyses
helm upgrade iris k8s/helm/iris-api -n iris --reuse-values --set env.FAULT_LATENCY_MS=1
kubectl argo rollouts get rollout iris -n iris --watch

# 3. bad release: 20% errors -> expect analysis FAIL at 25% and an automatic abort
helm upgrade iris k8s/helm/iris-api -n iris --reuse-values --set env.FAULT_ERROR_RATE=0.2
kubectl argo rollouts get rollout iris -n iris --watch
kubectl -n iris logs job/<analysis-job> # the canary-check verdict that stopped it
```

Evidence to keep: the `get rollout` screens for the good and bad release, the failing Job's log, and the error rate
seen by users during the bad canary (only the canary share should have been hit).

## 6. Interview questions

**How do you add canary analysis to an existing Helm chart without breaking current users?**
Behind a flag that defaults to off, with the pod spec shared through a helper, and prove the default output is
unchanged by diffing a render from before and after the change. CI then renders both modes on every push.

**Why does the analysis Job need no ServiceAccount permissions?**
Argo passes the canary and stable pod-template hashes as arguments; the Job only queries Prometheus over HTTP.
Least privilege by design, with the token not even mounted.

**What does setWeight 25 mean without a service mesh?**
Argo scales the canary ReplicaSet to roughly 25% of the pods; the Service spreads traffic across all pods, so the
share is approximate and moves in steps of one pod. Exact weights need a traffic router.

**Your CI step `! grep -q X file` never failed even when X was present. Why?**
Bash's `set -e` does not apply to commands negated with `!`. Use `if grep -q X file; then exit 1; fi`.

**Why fail the rollout when the analysis is inconclusive?**
Too little traffic means no evidence. Promoting on no evidence turns a canary into a slow full rollout. Fail
closed, then fix the cause: a longer window, a larger weight, or synthetic traffic during the analysis.
