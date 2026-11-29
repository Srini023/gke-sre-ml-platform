# Day 16 – CI on GitHub Actions and a CI Gate Drill

**Date:** 29 Nov 2026 · **Workflow:** [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) · **Commits:** lint fixes, `0580762` (CI), `600a6a9` (badge) · **Drill:** PR #1 (closed, not merged)

Day 16 added continuous integration. Every push to `main` and every pull request now runs lint, tests, chart and Terraform checks, and an image vulnerability scan, all without cloud credentials. A deliberately failing pull request proved that the gate catches a bad change.

## Results

| Item | Result |
|---|---|
| First CI run (#1) | All 4 jobs green |
| Gate drill (PR #1) | Python job red on the broken test; the other 3 jobs green; PR closed unmerged, branch deleted |
| Tests enforced | 27: app 9, slo-report 10, gke-guard 3, log-parser 5 |
| SLO rules enforced | Chart must render exactly 8 recording rules and 4 alerts |
| Image scan | Trivy: no CRITICAL vulnerabilities with a fix available |
| Cost | GitHub Actions is free for public repositories |

## The four jobs

| Job | Steps | Why |
|---|---|---|
| **python** | `pip install`, `ruff check app tools`, `python train.py`, pytest for the app and the 3 tools | `model.joblib` is gitignored, so CI trains it before the app tests |
| **helm** | `helm lint`, `helm template --api-versions monitoring.coreos.com/v1`, count `record:` and `alert:` lines | Protects the Day 13 SLO rules from being broken silently |
| **terraform** | `fmt -check -recursive`, `init -backend=false`, `validate` | Checks the code without touching GCS state or GCP |
| **image** | `docker build`, Trivy `--severity CRITICAL --ignore-unfixed --exit-code 1` | Fails only on critical issues that already have a fix |

Workflow-wide settings:

- `on: push (main), pull_request, workflow_dispatch`.
- `permissions: contents: read`: the job token can only read the repository.
- `concurrency` with `cancel-in-progress`: a newer push cancels the older run on the same branch.

## Lint setup

Ruff 0.17 flagged 30 style issues on the first local run. A `pyproject.toml` now makes the rules explicit, so the laptop and CI agree:

```toml
[tool.ruff]
line-length = 120
target-version = "py312"
src = ["app", "tools/gke-guard", "tools/log-parser", "tools/slo-report"]
extend-exclude = ["app/.venv"]

[tool.ruff.lint]
select = ["E", "F", "W", "I", "UP"]
ignore = ["E501", "UP031"]
```

- `src` tells ruff that `main` and `slo_report` are our own modules, so imports sort correctly.
- `ruff check --fix` applied 15 safe fixes (import order, `X | None` instead of `Optional[X]`).
- `UP031` (`%` formatting) is ignored: it is style, not a bug.

## The gate drill

```bash
git switch -c ci-gate-drill
cat > app/test_ci_gate.py <<'EOF'
def test_ci_gate_drill():
    assert 1 + 1 == 3   # deliberately failing
EOF
git add app/test_ci_gate.py && git commit -m "drill: deliberately failing test to prove the CI gate"
git push -u origin ci-gate-drill      # then open a pull request on GitHub
```

What happened:

1. The push alone did not run CI: the workflow runs on pushes to `main` and on pull requests. Opening the PR started it.
2. **Python – ruff + pytest** failed after 28 s. Install, Lint and Train model passed; **App tests** failed with `assert (1 + 1) == 3`, `1 failed, 9 passed`, `Process completed with exit code 1`.
3. The **Tool tests** step never ran: a job stops at its first failed step (fail fast).
4. Helm (5 s), Image + Trivy (52 s) and Terraform (8 s) stayed green. Jobs are independent, so the red one points straight at the problem.
5. The PR was closed without merging and the branch deleted, on GitHub and locally (`git branch -D`, `git fetch --prune`).

**Key lesson:** GitHub still showed "Merging can be performed automatically" while the check was red. **CI reports; branch protection enforces.** Blocking a merge needs a ruleset that requires the CI checks to pass. It is off in this solo repo, where changes go straight to `main`.

![First CI run: all 4 jobs green](images/day16-ci-green.png)

![PR with one failing check](images/day16-ci-gate-red.png)

![Failing test in the CI log](images/day16-ci-failure-log.png)

![PR closed with unmerged commits, branch deleted](images/day16-pr-closed-unmerged.png)

## Errors and fixes

| Problem | Cause | Fix |
|---|---|---|
| Ruff: 30 issues | No config, so ruff 0.17 defaults applied | `pyproject.toml` with explicit rules; `ruff check --fix` |
| The `&&` chain stopped after ruff | ruff exits 1 when it finds issues | Ran terraform fmt and helm lint separately |
| `helm lint`: "icon is recommended" | Info only; icons matter for published charts | Ignored |
| Pushing the drill branch started no CI run | Workflow triggers are `push` to `main` and `pull_request` | Opened the PR |

## Interview questions

**What does CI do in an SRE team?** It runs the same checks on every change on a clean machine, so problems are caught before they reach a cluster. This is shift-left: the cheapest place to find a bug is before merge.

**Why run CI without cloud credentials?** Least privilege. Lint, tests, `terraform validate` and an image scan need no access to GCP, so a compromised workflow or a malicious pull request has nothing to steal.

**Does a red check stop a merge?** Not by itself. Branch protection or a ruleset that requires the checks does. CI informs; protection enforces.

**Why `--ignore-unfixed` in Trivy?** It fails the build only for vulnerabilities that have a fix available. Blocking on issues nobody can fix yet trains people to ignore the scanner.

**Why test that the chart renders 8 rules and 4 alerts?** The SLO alerts are only useful if they exist. A template change that silently drops them would leave the service unmonitored, and CI now catches that.

**How did you prove the gate works?** A deliberately failing test on a branch, opened as a pull request. The Python job went red with the exact assertion; the PR was closed unmerged. The same idea as the Day 13 fault-injection drills: a check you have never seen fail is not proven.

## Kubernetes troubleshooting drill (local kind cluster)

Six intentionally broken workloads ([`k8s/drills/broken.yaml`](../k8s/drills/broken.yaml)) were deployed to a free local [kind](https://kind.sigs.k8s.io/) cluster, diagnosed from evidence, and fixed.

**Setting up the cluster was a troubleshooting exercise too.** `kind create cluster` failed with `connection refused` to the API server; the first line warned "cgroup v1 is deprecated". `stat -fc %T /sys/fs/cgroup` returned `tmpfs` (cgroup v1). Recent kubelets refuse to run on cgroup v1, so the static control-plane pods never started. Fix: `%USERPROFILE%\.wslconfig` with `[wsl2]` / `kernelCommandLine = cgroup_no_v1=all`, then `wsl --shutdown`. The check then returned `cgroup2fs`, and the cluster (Kubernetes v1.37) was Ready in 13 s.

| App | Status seen | Evidence | Fix |
|---|---|---|---|
| shop-web | ImagePullBackOff | `failed to resolve reference "docker.io/library/nginx:1.99-doesnotexist": not found` | Real image tag |
| orders | Error / Running between crashes, 6 restarts | Last State `Error`, exit code 1; log `FATAL: DB_HOST is not set` | Supplied `DB_HOST`; app validates config at start |
| reports | OOMKilled loop, 6 restarts | `Reason: OOMKilled`, exit code 137, `Limits: memory: 64Mi` | Stream instead of buffering 300 MB (better than raising the limit) |
| analytics | Pending, no node | `0/1 nodes are available: 1 Insufficient cpu. Preemption is not helpful` | CPU request 50 to `100m` |
| payments | Running, 0/1 Ready | `Readiness probe failed: HTTP probe failed with statuscode: 404` on `/healthz` (x24) | Probe path `/` |
| catalog | Running 1/1, yet unreachable | `endpoints/catalog <none>`; client `Connection refused`; selector `app: catalogue` vs label `app: catalog` | Selector fixed; EndpointSlice listed 2 IPs; client got "Welcome to nginx!" |

Triage order used: `get pods` → `describe` (Events, Last State) → `logs` → `get events` → `get svc,endpointslices`.

**Lessons**

- **Running is not working.** Container running → pod Ready → Service has endpoints → client connects. Check every layer.
- **Read RESTARTS and Last State, not just STATUS.** Crashing pods were caught showing `1/1 Running` between crashes.
- **`logs --previous` can fail after many restarts**: old containers are cleaned up. Read the current container during a Running window.
- **v1 Endpoints is deprecated**: use `kubectl get endpointslices`.
- **Patching a pod template triggers a rollout**, so pod names change.
- **`kubectl set` / `patch` are for drills and emergencies.** In production, make the change in Git/Helm so Argo CD does not revert it.

```bash
kind create cluster --name drill --wait 120s
kubectl apply -f k8s/drills/broken.yaml
kubectl get pods -n drill -o wide
kubectl describe pod -n drill -l app=<name> | tail -25
kubectl logs -n drill -l app=<name>
kubectl get svc,endpointslices -n drill
kind delete cluster --name drill
```
