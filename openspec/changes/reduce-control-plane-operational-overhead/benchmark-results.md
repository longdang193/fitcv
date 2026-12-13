# Operational overhead benchmark results

## SQLite storage workload

Measured on Python 3.13.5, SQLite 3.49.1, Windows 10 build 19045, 12 CPUs.
The fixed synthetic workload used one warmup and three measured iterations,
8,185-byte PDF blobs, 10 CV jobs per run, 500 Console events, 200 deliveries,
25 conflicts, 10 journals, and run sizes 50, 250, and 1,000. Run-job requests
returned pages of at most 20 items. Row and payload counts are measured cursor
materializations; full-population aggregate queries still inspect the normalized
rows needed for accurate totals. Ordinary listing returned zero PDF bytes.

| Storage operation | Baseline p50 / p95 ms | Post p50 / p95 ms | Baseline → post SQLite statements | Post PDF bytes |
| --- | ---: | ---: | ---: | ---: |
| Run jobs, 50, unfiltered | 67.847 / 70.797 | 50.786 / 51.030 | 50 → 16 | 0 |
| Run jobs, 50, filtered | 51.178 / 52.928 | 41.491 / 41.622 | 22 → 16 | 0 |
| Run jobs, 250, unfiltered | 257.492 / 264.790 | 212.627 / 215.624 | 44 → 16 | 0 |
| Run jobs, 250, filtered | 238.018 / 268.841 | 205.414 / 210.195 | 30 → 16 | 0 |
| Run jobs, 1,000, unfiltered | 934.258 / 967.736 | 807.072 / 821.590 | 34 → 16 | 0 |
| Run jobs, 1,000, filtered | 991.053 / 1,208.202 | 778.389 / 798.104 | 30 → 16 | 0 |
| Console events, 50-row page | 39.807 / 40.981 | 23.015 / 24.849 | 7 → 8 | 0 |
| Run detail, 1,000 jobs | 146.929 / 153.163 | 13.294 / 14.856 | 12 → 13 | 0 |
| Run list, 50 rows | 11.254 / 11.858 | 6.220 / 6.526 | 2 → 5 | 0 |
| Status update, 250 jobs | 29.250 / 35.513 | 9.423 / 9.979 | 92 → 10 | 0 |
| Stage snapshot, 250 jobs | 104.901 / 127.147 | 47.640 / 51.056 | 862 → 774 | 0 |

Post-change query traces executed zero DDL statements. Job-list and run-detail
p50 latency improved in this sample. At 1,000 jobs, query time still grows with
population size because grouped totals must cover all matching normalized rows.
Console event statement count increased from 7 to 8, so no statement-count
reduction is claimed for that route; its 50-row-page latency fell in this sample.
Status update statements fell 89%, with measured write-lock p50 falling from
15.849 ms to 0.380 ms. Stage snapshot statements fell 10%, with lock p50 falling
from 82.803 ms to 19.430 ms. Run-detail peak memory fell from 1,367,367 to
790,281 bytes. Run-list statement count rose from 2 to 5 while returned payload
bytes fell from 944,986 to 486,207 because summaries omit large compatibility
payloads.

## LLM transport workload

Each iteration made 10 requests per stage against the benchmark's local loopback
mock server. Timings include local runtime, parsing, pacing, scheduling, and
mock-server overhead; they exclude remote provider inference.

| Stage | Baseline p50 / p95 ms | Baseline clients / TCP connections | Post p50 / p95 ms | Post clients / TCP connections | Requests per iteration |
| --- | ---: | ---: | ---: | ---: | ---: |
| Ranking | 518.079 / 1629.760 | 1 / 1 | 340.744 / 1499.293 | 1 / 1 | 10 |
| Enrichment | 3582.855 / 3825.950 | 10 / 10 | 582.793 / 607.914 | 1 / 1 | 10 |
| CV workflow | 3391.896 / 3392.597 | 10 / 10 | 380.826 / 382.086 | 1 / 1 | 10 |

Post-change maximum traced memory was 9,503,050 bytes for ranking, 255,039 bytes
for enrichment, and 401,719 bytes for the CV adapter probe. Each stage closed
every client it created after the iteration settled; the shared pool remained
within its configured eight-client bound. Enrichment and CV each reduced client
creation and accepted TCP connections from 10 to 1 per 10-request iteration and
improved both measured latency percentiles in this local sample. Ranking p50 and
p95 also fell in this sample; three iterations are too few to establish stable
production latency changes.

The original benchmark called the CV adapter without a transport scope, which
bypassed the production workflow's worker-scoped pool. The benchmark now passes
the shared scope created by `build_runtime_workflow`, so post-change CV figures
measure the supported reuse path; baseline CV figures measured the previous
per-call-client behavior.
