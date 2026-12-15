# System design 2 – Multi-region failover for a travel booking platform (one-page revision)

**Prompt:** a booking platform runs in one GCP region (europe-west3). Make it survive the loss of the whole region.
Search API, booking service (payments, reservations), PostgreSQL. **Golden rules:** one writer for bookings; assume every
request can arrive twice; a drill confirms readiness, it doesn't discover it.

## 1. Requirements

| Question | Assumed answer |
|---|---|
| RTO / RPO | Search: RTO 5 min, data rebuildable. Booking: RTO 30 min, **RPO 0 for confirmed bookings** |
| Budget | ~1.5x today's cost |
| Writes | Single write leader for bookings; no multi-region writes |
| Retries | Clients send an idempotency key per checkout |
| Dependencies | Payment provider and two suppliers allowlist only europe-west3 IPs; images only in europe-west3 Artifact Registry |
| Failover decision | Search automatic (global LB); booking manual (incident commander + SRE on-call) after ~10 min of confirmed failure |
| Failback / testing | Planned, off-peak, after 24 h stable; drills quarterly |

## 2. Data, capacity, traps

| Data | Replication | Why |
|---|---|---|
| Bookings, reservations, payment state, idempotency records | **Synchronous** | RPO 0 |
| Search data, caches, reporting | Asynchronous | Rebuildable, staleness OK, read-heavy |

- Cloud SQL / AlloyDB cross-region replicas are **async**: no RPO 0 on their own. Use **Spanner multi-region** (quorum
  commits, automatic leader, no split brain) or **Postgres with a synchronous standby** (commits block if the standby fails).
- Cost: roughly 7–10 ms extra per booking commit between nearby European regions (approximate); search never pays it.
- Capacity: search active-active at ~75% of peak per region (= 1.5x). Pre-raise quotas and use reservations in the DR
  region: in a regional disaster everyone scales at once.
- Traps fixed before go-live and **proven continuously**: dual-allowlist both regions' egress IPs (synthetic payments and
  supplier calls from region B), replicate images to both regions, secrets/keys/config available per region, same Terraform for both.

## 3. Architecture

```text
             Cloud DNS + CDN + global HTTPS LB  (search: nearest region; booking: to the API in either region)
 Region A europe-west3                                   Region B europe-west4
 Search API, Booking API, Redis, search data (async)     Search API, Booking API, Redis, search data (async)
 Egress NAT IPs (allowlisted)                            Egress NAT IPs (allowlisted)
                      \_____ Booking DB: Spanner multi-region (one leader, quorum commit) _____/
 Global: Pub/Sub, Secret Manager. Images in both regions' registries.
```

Single writer: no conflicting bookings, simple consistency, easy reconciliation. Booking API runs in both regions and
writes to the leader, so failover moves only the database leader.

## 4. Booking failover runbook (~30 min = RTO)

| # | Step | Target |
|---|---|---|
| 1 | Confirm a real regional outage from independent sources (GCP status, external probes from other regions, our error rates) | ≤ 10 min |
| 2–3 | Freeze booking writes in A; **fence** the old primary (revoke DB credentials/IAM, firewall, write-disabled flag). If A can still write: do not promote | ≤ 5 min |
| 4–5 | Promote the DB in B (Spanner: automatic); redirect booking traffic, ramp up, expect cold caches | ≤ 10 min |
| 6–8 | Verify payments and suppliers from B; **reconcile in-flight bookings** with the payment provider by idempotency key; synthetic book/pay/cancel/refund | ≤ 5 min |
| 9 | Communicate: status page, support, leadership; timestamp every step | throughout |
| 10 | Stay in B until root cause known, A stable 24 h, replication rebuilt, failback plan reviewed | — |

## 5. Double charges after failover

Cause: a lost response led to a retry, or messages were replayed, and the provider saw a "new" payment. Prevention:
one idempotency key per checkout, stored in the synchronously replicated DB **and passed to the payment provider**;
consumers dedupe by message ID (Pub/Sub is at-least-once); a reconciliation job alerts on booking/charge mismatches.
*Design for at-least-once delivery, not exactly-once.*

## 6. Drills and readiness

Test → CERT → game days → partial failover → full failover off-peak. Success and **abort criteria** agreed beforehand;
measure booking and payment success, latency, reconciliation, **actual RTO/RPO vs target**. Between drills: synthetic
bookings from B, replication monitoring, dependency checks, image/secret validation, scaling tests. Alternate tabletop
exercises (people and process) with real failovers, at least two real ones a year.

## 7. Trade-offs

| Decision | Choice | Cost |
|---|---|---|
| Sync vs async | Sync only for booking-critical data | ms per booking write |
| Spanner vs Postgres sync standby | Spanner | Migration and price; gains RPO 0 and no split brain |
| Booking failover | Manual | ~10 min to confirm; avoids failing over on a monitoring glitch |
| DR capacity | 75% + 75% | Reduced capacity on day one of a disaster |
