# `churches_due_for_fetch` performance baseline (#113)

Observed 2026-12-10 (UTC evening). This records one point in time. It is not a
guarantee of how the query performs in production now.

## How it was measured

- **Query.** `backend.db.repository._due_fetch_sql(fresh_days=30,
  backoff_hours=48, limit=50, by_demand=True, claim=False)`. These are the
  fetch stage's defaults and `crawl.yml`'s batch of 50.
  `claim=False` drops `FOR NO KEY UPDATE OF c SKIP LOCKED`, because Postgres
  rejects row locks in a read-only transaction. Everything else matches the
  query the fetch stage runs: the WHERE, the ORDER BY, the seed join and the
  LIMIT.
- **Production.** `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` ran in a
  transaction that started with `SET TRANSACTION READ ONLY`. The script
  checked `transaction_read_only = on` first, and the transaction was rolled
  back at the end. A session-level
  `options=-c default_transaction_read_only=on` is **ignored by the Supabase
  pooler**, and `show default_transaction_read_only` reported `off`. Use the
  per-transaction form. Each version ran 3 times; the timings below are the
  warm runs.
- **Code versions.** `main` is `fd43a00`. `branch` is this PR, with the new
  normalisation and without migration 0010, which has not been applied to
  production.
- **Local comparison.** `churchmap_perf` is a local Postgres 16 database with
  pgvector, all migrations applied and a synthetic 135,000-church corpus:
  9,542 churches with a website and 7,633 crawled. Migration 0010 ran there,
  and the run without the index dropped it inside a rolled-back transaction.

## Production (134,987 churches, 9,581 with a website)

| Code | Planning | Execution (warm) | Seed bind |
|---|---|---|---|
| main `fd43a00` | 0.6 ms | 115–117 ms | 59,031 bytes JSON, 1,350 rows |
| branch, no index | 0.6–0.7 ms | 142–144 ms | 57,415 bytes JSON, 1,314 rows (respellings dedupe) |

The first run on main took 1,078 ms. That was a cold cache; later runs were
warm. Every block came from shared buffers (`read=0`). Plan shape, the same
for both versions:

```
Limit (50) <- Sort <- Hash Join [seed]                        main 113 ms / branch 138 ms
  Hash Join [latest_attempt]                                   79 ms
    Hash Join [latest_ok]                                      57 ms
      Seq Scan churches  rows=9581 (filter website<>'')        34 ms, 5,194 buffers
      Aggregate <- Seq Scan raw_crawl_artifacts rows=10,058    13 ms, 1,363 buffers
    Aggregate <- Seq Scan raw_crawl_artifacts rows=13,302      14 ms, 1,363 buffers
  Hash <- Function Scan jsonb_array_elements rows=1350/1314    0.25 ms
```

What the plan shows:

1. **No index served the metro join.** The old `(lower(city), lower(state))`
   index does not match `UPPER(BTRIM(...state))` / `LOWER(BTRIM(...city))`.
   `churches` is read with a Seq Scan of all 5,194 heap pages to find the
   9,581 rows with a website.
2. **Evaluating the city/state key is the largest single cost.** The seed hash
   join itself takes about 32 ms on main. On the branch it takes about 59 ms,
   because the key adds five `regexp_replace` calls per churches row: three
   for the St./Ft./Mt. expansion and one zero-width deletion each for city and
   state. That accounts for the +27 ms. Migration 0010 does not recover it: the
   hash join recomputes both keys from the heap tuple whichever scan feeds it.
3. **The seed is negligible.** The `jsonb_array_elements` scan takes 0.25 ms,
   and the 57 KB bind is a single parameter. Switching to
   `unnest(text[], text[], int[])` would save well under 1 ms of server time
   and add binding code, so it was **not done**.

## Migration 0010: partial expression index (local only)

| Local `churchmap_perf`, branch code | churches access | Execution |
|---|---|---|
| without 0010 | Seq Scan, 1,424 buffers, 6.7 ms | 43–51 ms |
| with 0010 | Bitmap Index Scan on `idx_churches_metro_key_with_website`, then Bitmap Heap Scan, 2.3 ms | 40–42 ms |

The planner uses the index for the `website IS NOT NULL AND website <> ''`
partial predicate. It replaces the full-table scan with a scan of only the rows
that have a website. The index is 280 kB locally. The hash join still
recomputes the key expressions per row; Postgres does not reuse index
expression values in a hash join. So the index removes the scan cost, not the
regex cost.

The synthetic table is narrower than production's: 1,424 pages against 5,194.
On production the churches scan is about 34 ms of the ~142 ms. **The
production gain is not measured** until the migration is applied. To measure
it, rerun the same read-only EXPLAIN afterwards and compare the `churches` node.

## Conclusion

At about 120–145 ms per call, a few calls a day, this query is not a
bottleneck. The index fixes the documented mismatch and removes the full scan
of `churches`. The seed stays as JSON.
