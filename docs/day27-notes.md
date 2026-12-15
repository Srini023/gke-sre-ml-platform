# Day 27 – Sliding window in Python, and multi-region failover design

**Date:** 15 Dec 2026
**Result:** two pieces of interview practice. (1) A Python drill: find the busiest 60-second window of errors in a
sorted list of timestamps, solved as a simple O(n²) scan and as an O(n) two-pointer sliding window, checked against
each other. (2) System design 2: multi-region failover for a travel booking platform on GCP, written up in
[system-design-2-multi-region-failover.md](system-design-2-multi-region-failover.md).

## 1. The problem

Given sorted error timestamps in seconds, return the largest number of errors in any 60-second window and where it
starts. This is the batch version of an alert such as "more than 5 errors in 1 minute"
(`increase(errors_total[1m])` in Prometheus).

```text
times = [1, 5, 30, 61, 62, 63, 90, 100, 119, 200, 210, 400]
answer = (6, 61)    # window 61 <= t < 121 holds 61, 62, 63, 90, 100, 119
```

## 2. Simple version: O(n²)

```python
def max_errors_simple(times, window=60):
    if not times:
        return (0, None)
    best_count, best_start = 0, None
    for i in range(len(times)):                       # each error as a window start
        count = 0
        for t in times:                               # count errors inside [start, start + window)
            if times[i] <= t < times[i] + window:     # chained comparison
                count += 1
        if count > best_count:
            best_count, best_start = count, times[i]
    return (best_count, best_start)
```

Easy to read and obviously correct, but it rescans the whole list for every start: n x n checks.

## 3. Two pointers: O(n) time, O(1) extra memory

```python
def max_errors_in_window(times, window=60):
    if not times:
        return (0, None)
    left = 0
    max_count, best_start = 0, None
    for right in range(len(times)):                   # right = newest error added
        while times[right] - times[left] >= window:   # oldest no longer fits
            left += 1                                 # while, not if: several may drop out
        count = right - left + 1                      # both ends count: the + 1 matters
        if count > max_count:
            max_count, best_start = count, times[left]
    return (max_count, best_start)
```

**Why O(n) with a loop inside a loop:** `left` only moves forward and never resets. Over the whole run `right` moves n
times and `left` at most n times, so at most 2n steps (amortised analysis).

| Errors | Simple, about | Two pointers, at most |
|---|---|---|
| 12 | 144 checks | 24 steps |
| 10,000 | 100 million | 20,000 |
| 1,000,000 | 1 trillion | 2 million |

## 4. Hand trace at `right` = 119

```text
119 - 1  = 118 >= 60  -> left to 5
119 - 5  = 114 >= 60  -> left to 30
119 - 30 =  89 >= 60  -> left to 61
119 - 61 =  58 <  60  -> stop
count = 8 - 3 + 1 = 6      (first attempt gave 5: the classic off-by-one; both ends of the window count)
```

## 5. Testing

Both versions agree on these cases; comparing a fast solution with a brute-force one is a cheap way to catch bugs.

| Input | Expected | Checks |
|---|---|---|
| `[]` | `(0, None)` | Empty input |
| `[5]` | `(1, 5)` | Single item, the + 1 |
| `[0, 60]` | `(1, 0)` | Half-open window: exactly 60 apart is outside |
| `[0, 59]` | `(2, 0)` | Just inside |
| `[7, 7, 7]` | `(3, 7)` | Duplicate timestamps |

A file that only contains `def` blocks prints nothing: defining a function does not run it. The test calls go under
`if __name__ == "__main__":`, which runs when the file is executed directly but not when it is imported, the same
pattern as the tools in this repo.

## 6. Variations worth knowing

| Situation | Approach |
|---|---|
| Timestamps not sorted | Sort first (O(n log n)), then slide |
| Live stream or a file too big for memory | Read line by line, keep a `collections.deque` of times in the window: append new, pop old from the left |
| Rate limiter (100 requests per user per minute) | The same window per user; at scale, fixed-window or token-bucket counters in Redis |
| Alert fires late | Fixed one-minute buckets can split a burst across two minutes; a sliding window catches it |

## 7. System design 2 in brief

Multi-region failover for search plus bookings: search active-active with async data; booking-critical data
(bookings, payment state, idempotency keys) **synchronously** replicated (Spanner multi-region, or Postgres with a
synchronous standby; Cloud SQL cross-region replicas are async); a single write leader; fence the old primary before
promoting; reconcile in-flight payments by idempotency key; fix IP allowlists and regional image registries before a
disaster; drills with abort criteria that confirm readiness rather than discover it.
Details: [system-design-2-multi-region-failover.md](system-design-2-multi-region-failover.md).

## 8. Interview questions

**Walk me through the busiest-window problem.**
Brute force first (O(n²)), then two pointers: `right` adds the newest error, `left` drops errors 60 or more seconds
older, window size `right - left + 1`, keep the maximum. O(n) time, O(1) extra memory.

**Why `while` and not `if`?**
One new error can push several old ones out at once (at 119, errors 1, 5 and 30 all leave). An `if` would overcount.

**How would you catch the off-by-one?**
Smallest cases first: one error must give count 1. Then compare with the brute force on a few inputs.

**Is the window `[start, start + 60)` or `[start, start + 60]`?**
Ask; it changes results when errors are exactly 60 apart. Half-open matches Prometheus range vectors and most rate
limiters, and `[0, 60]` is in the tests.
