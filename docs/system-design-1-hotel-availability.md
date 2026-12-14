# System design 1 – Highly available hotel-availability API (one-page revision)

**Prompt:** design a hotel-availability search API for a travel site: 5,000 requests/s at peak, users mostly in Europe,
99.9% availability. **Golden rule:** search never waits on a supplier.

## 1. Requirements (ask first)

| Question | Assumed answer | Design impact |
|---|---|---|
| Read/write ratio? | ~1,000 searches per update | Cache-first |
| Freshness? | 1–2 min stale is fine; price re-checked at booking | CDN ~60 s, short cache lifetimes |
| Stale answer or error? | Stale is better | Serve stale when the backend struggles |
| Latency? | p99 < 300 ms | No slow calls on the request path |
| Users and peaks? | 80% Europe; peak = 3x normal | Regions, CDN, autoscaling |
| Data size? | 500k hotels x 365 days ≈ 180 M rows | DB and cache sizing |

## 2. SLOs and capacity

| SLI (measured at the load balancer) | SLO |
|---|---|
| Availability: good ÷ valid requests (4xx excluded; 5xx and timeouts bad) | 99.9% / 30 days = **43.2 min** budget |
| Latency: share of searches within 300 ms | 99% |
| Freshness: share of hotels updated in the last 5 min | 99% |

Pods: 5,000 ÷ 500 req/s = **10**. Two zones: 10 + 10 = 20. Three zones (any two carry peak): 5 x 3 = **15**.
With 30% headroom: 5,000 ÷ 350 ≈ 15 needed, 8 per zone = **24**. HPA for the 3x daily swing; the floor still survives a zone loss.

## 3. Architecture

```text
READ  (fast):        User -> DNS -> CDN (~60 s) -> global LB -> API pods (GKE, 3 zones) -> Redis -> DB read replicas
WRITE (background):  Suppliers -> ingestion -> Pub/Sub -> workers -> DB primary -> replicas; expire/refresh Redis
```

| Box | Why | GCP |
|---|---|---|
| CDN | Popular searches are identical; staleness allowed | Cloud CDN |
| LB | Spreads across zones/regions, drops unhealthy backends | Global external HTTPS LB |
| API pods | Stateless, easy to scale and replace | GKE regional + HPA |
| Cache | 1,000:1 reads; protects the DB | Memorystore for Redis (HA) |
| DB | Source of truth; replicas read, primary writes | Cloud SQL Postgres (Spanner at scale) |
| Queue | Smooths supplier bursts; a broken supplier cannot hurt search | Pub/Sub |

## 4. Failure deep dives

**Redis fails at peak:** all traffic hits the DB, so a cache outage becomes a full outage (cascading failure).
Defences: Redis HA; layers in front (CDN, small in-pod cache); request coalescing (single-flight); serve stale;
load shedding, rate limits, circuit breakers; warm the cache gradually on recovery; replicas sized for a cache-miss share;
test with a game day. *Losing the cache should degrade performance, not take down the service.*

**A supplier stops updating (silent failure):** everything looks green but data goes stale: sold rooms shown, old prices,
failures at booking. Detect with per-supplier time-since-last-update (relative to its normal rhythm), queue lag, update rate
and booking success rate; freshness SLO. Mitigate: mark the supplier stale, live-check at booking, tell the partner team.
*Alert on availability **and** freshness.*

## 5. Operations

- **Deploys:** Argo Rollouts canary 25 → 50 → 100%, automated analysis on error rate, p99 and minimum traffic, auto-rollback
  ([tested live](day26-notes.md): a 20%-error release was caught at 25% and rolled back, ~4.8% of requests affected for ~3 min).
  Use a traffic router for exact per-request weights (keep-alive skews pod-count weights). Expand/contract DB changes; feature flags.
- **Alerting:** page on user symptoms only (fast burn 14.4x over 1 h with a 5-min check; SLO breach now; freshness badly
  breached); ticket for slow burn (3x over 6 h), pod restarts, disk 70%, certs expiring, cache hit ratio drift. Every page has a runbook.
- **Region loss (europe-west3):** active-active in two regions behind the global LB; surviving region sized for 100% of peak;
  promote the DB replica for writes (state RPO: seconds of updates; RTO: minutes); expect cold caches; prove it with failover drills.
  Favour availability over perfect freshness because 1–2 min staleness is accepted. *A regional outage becomes a degradation.*

## 6. Trade-offs

| Decision | Choice | Cost |
|---|---|---|
| Freshness vs availability | Allow 1–2 min stale | Some users see a room that just sold |
| Cloud SQL vs Spanner | Cloud SQL + replicas | Revisit if writes or global consistency grow |
| 2 vs 3 zones | 3 zones | More parts, but 50% spare instead of 100% |
| Active-active vs passive | Active-active | Higher cost; failover proven daily |
